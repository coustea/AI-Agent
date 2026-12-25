// helpers_test.go 提供 router 测试共享的信封断言、请求指纹与 Usage 数据辅助函数。
package router_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/provider"
)

// requestFingerprint 按网关规则对请求体做规范化 JSON 后计算 SHA-256 指纹。
func requestFingerprint(t *testing.T, body string) string {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader([]byte(body)))
	// UseNumber 保留数字原始字面量，避免 float64 精度损失改变指纹结果。
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		t.Fatal(err)
	}
	var trailing any
	// 只允许一个完整 JSON 值，拒绝尾随内容以保证规范化输入合法。
	if err := decoder.Decode(&trailing); err != io.EOF {
		t.Fatalf("decode trailing json: %v", err)
	}
	// 重新紧凑编码可消除空白与排版差异并规范对象键顺序，得到网关使用的规范化字节。
	canonical, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	// 对规范化 JSON 计算 SHA-256 并输出十六进制字符串，与网关请求去重指纹算法一致。
	digest := sha256.Sum256(canonical)
	return hex.EncodeToString(digest[:])
}

// insertUsageRecord 直接插入测试 Usage 记录并补充必要默认值。
func insertUsageRecord(t *testing.T, env *testEnv, record model.UsageRecord) model.UsageRecord {
	t.Helper()
	// 仅在调用方未指定时补默认值，保留显式字段以精确构造各个用例。
	if record.RequestID == "" {
		record.RequestID = "req-insert"
	}
	// 时间统一为 UTC，与数据库时间列的存储约定一致。
	if record.CreatedAt.IsZero() {
		record.CreatedAt = time.Now().UTC()
	}
	// 默认标记已完成，便于统计类测试直接计数。
	if record.Status == "" {
		record.Status = model.UsageStatusCompleted
	}
	// 补齐模型与 Provider 默认值，避免断言或统计依赖空字符串。
	if record.Model == "" {
		record.Model = "test-model"
	}
	if record.Provider == "" {
		record.Provider = provider.OpenCodeGo
	}
	// 直接写库绕过路由链路，构造查询、统计或清理测试所需的前置数据。
	if err := env.db.Create(&record).Error; err != nil {
		t.Fatal(err)
	}
	return record
}

// waitForUsageRow 轮询等待指定 Run 出现指定状态的记录，用于验证异步可见性。
func waitForUsageRow(t *testing.T, env *testEnv, runID, status string) model.UsageRecord {
	t.Helper()
	// 设置 3 秒轮询上限，等待异步计量任务落库后记录可见。
	deadline := time.Now().Add(3 * time.Second)
	for {
		var row model.UsageRecord
		// 按 Run 与状态取最新记录，匹配即返回以容忍记录经历中间状态。
		err := env.db.Where("run_id = ? AND status = ?", runID, status).Order("id DESC").First(&row).Error
		if err == nil {
			return row
		}
		// 超时仍未出现目标状态视为异步持久化失败，并带出最后一次查询错误。
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for run %s status %s: %v", runID, status, err)
		}
		// 短暂休眠后再查，避免高频轮询给数据库造成压力。
		time.Sleep(20 * time.Millisecond)
	}
}

// decodeEnvelopeData 校验普通接口成功信封，并把 data 解码到 dst。
func decodeEnvelopeData(t *testing.T, body []byte, dst any) {
	t.Helper()
	// 仅声明统一信封外层，data 保留原始字节以便按调用方目标类型二次解码。
	var envelope struct {
		Code    int             `json:"code"`
		Message string          `json:"message"`
		Data    json.RawMessage `json:"data"`
	}
	// 非 JSON 响应直接失败，防止错误页面被误判为成功信封。
	if err := json.Unmarshal(body, &envelope); err != nil {
		t.Fatalf("decode envelope %q: %v", body, err)
	}
	// 成功信封固定 code=0 与 message=ok，任何偏差都暴露统一响应契约回归。
	if envelope.Code != 0 || envelope.Message != "ok" {
		t.Fatalf("unexpected envelope %q", body)
	}
	// 将 data 解码到 dst，失败时打印原始 data 以定位字段类型不匹配。
	if err := json.Unmarshal(envelope.Data, dst); err != nil {
		t.Fatalf("decode envelope data %q: %v", envelope.Data, err)
	}
}

// decodeObject 校验普通接口成功信封，并把 data 解码为通用 map，便于断言字段值。
func decodeObject(t *testing.T, body []byte) map[string]any {
	t.Helper()
	// 复用信封断言后解为通用 map，供字段级断言无需声明专用结构体。
	var value map[string]any
	decodeEnvelopeData(t, body, &value)
	return value
}

// usageRows 读取测试数据库中按写入顺序排列的全部 Usage 记录。
func usageRows(t *testing.T, env *testEnv) []model.UsageRecord {
	t.Helper()
	// 按主键升序读取全部记录，使返回顺序与写入顺序一致，避免顺序敏感断言不稳定。
	var rows []model.UsageRecord
	if err := env.db.Order("id ASC").Find(&rows).Error; err != nil {
		t.Fatal(err)
	}
	return rows
}

// encodeFields 把转发字段编码为可读 JSON，供失败断言输出完整请求体。
func encodeFields(t *testing.T, fields map[string]json.RawMessage) string {
	t.Helper()
	// 仅用于失败诊断输出，把转发字段编码为可读 JSON 帮助定位泄漏或映射错误。
	encoded, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	return string(encoded)
}
