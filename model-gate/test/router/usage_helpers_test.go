// usage_helpers_test.go 提供 Usage 断言、请求指纹与测试数据插入的共享辅助函数。
package router_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
)

// requestFingerprint 按网关规则对请求体做规范化 JSON 后计算 SHA-256 指纹。
func requestFingerprint(t *testing.T, body string) string {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader([]byte(body)))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		t.Fatal(err)
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		t.Fatalf("decode trailing json: %v", err)
	}
	canonical, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(canonical)
	return hex.EncodeToString(digest[:])
}

// insertUsageRecord 直接插入测试 Usage 记录并补充必要默认值。
func insertUsageRecord(t *testing.T, env *testEnv, record database.UsageRecord) database.UsageRecord {
	t.Helper()
	if record.RequestID == "" {
		record.RequestID = "req-insert"
	}
	if record.CreatedAt.IsZero() {
		record.CreatedAt = time.Now().UTC()
	}
	if record.Status == "" {
		record.Status = database.UsageStatusCompleted
	}
	if record.Model == "" {
		record.Model = "test-model"
	}
	if record.Provider == "" {
		record.Provider = "test"
	}
	if err := env.db.Create(&record).Error; err != nil {
		t.Fatal(err)
	}
	return record
}

// waitForUsageRow 轮询等待指定 Run 出现指定状态的记录，用于验证异步可见性。
func waitForUsageRow(t *testing.T, env *testEnv, runID, status string) database.UsageRecord {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for {
		var row database.UsageRecord
		err := env.db.Where("run_id = ? AND status = ?", runID, status).Order("id DESC").First(&row).Error
		if err == nil {
			return row
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for run %s status %s: %v", runID, status, err)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// decodeObject 把 JSON 响应解码为通用 map，便于断言字段值。
func decodeObject(t *testing.T, body []byte) map[string]any {
	t.Helper()
	var value map[string]any
	if err := json.Unmarshal(body, &value); err != nil {
		t.Fatalf("decode json %q: %v", body, err)
	}
	return value
}
