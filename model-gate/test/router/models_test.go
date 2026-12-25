// models_test.go 验证模型目录只返回显式注册模型，当前选择由网关保存并用于未指定模型的聊天。
package router_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"go.uber.org/zap"
)

// TestModelCatalogAndSelection 验证目录、选择校验及新运行使用已保存的当前模型。
func TestModelCatalogAndSelection(t *testing.T) {
	// 捕获上游实际收到的 model 字段，用于验证当前选择是否被聊天链路采用。
	var forwardedModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 解析转发请求体并记录 model，随后返回合法聊天响应让调用完成。
		body, _ := io.ReadAll(r.Body)
		var payload map[string]json.RawMessage
		_ = json.Unmarshal(body, &payload)
		_ = json.Unmarshal(payload["model"], &forwardedModel)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
	}))
	defer upstream.Close()
	// 初始化代理环境并创建 alice 的 API Key；目录、选择与聊天请求共用同一 Bearer 凭证。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "models", 0)
	auth := "Bearer " + apiKey

	// 获取模型目录，验证只暴露显式注册的模型及其能力字段。
	rec := env.request("GET", "/v1/models", auth, "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("list models: %d %s", rec.Code, rec.Body.String())
	}
	// 解码目录信封 data，覆盖对象类型、当前选择与每项模型能力字段。
	var catalog struct {
		Object  string `json:"object"`
		Current string `json:"current"`
		Data    []struct {
			ID              string `json:"id"`
			OwnedBy         string `json:"owned_by"`
			Vision          bool   `json:"vision"`
			ContextWindow   int    `json:"context_window"`
			MaxOutputTokens int    `json:"max_output_tokens"`
		} `json:"data"`
	}
	// 目录 data 必须是合法 JSON 列表结构，解码失败直接终止测试。
	if err := json.Unmarshal(decodeEnvelope(t, rec).Data, &catalog); err != nil {
		t.Fatal(err)
	}
	// 目录对象固定为 list，默认当前选择为 test-model，且列出全部 4 个注册模型。
	if catalog.Object != "list" || catalog.Current != "test-model" || len(catalog.Data) != 4 {
		t.Fatalf("unexpected catalog: %+v", catalog)
	}
	for _, item := range catalog.Data {
		// small-model 的窗口、最大输出与视觉能力需原样来自模型注册表，而非默认值。
		if item.ID == "small-model" && (item.ContextWindow != 1000 || item.MaxOutputTokens != 100 || item.Vision) {
			t.Fatalf("model capabilities not exposed from registry: %+v", item)
		}
		if item.ID == "test-model" && !item.Vision {
			t.Fatalf("test-model should expose vision=true: %+v", item)
		}
	}

	// 选择未注册模型必须被 400 拒绝，防止把任意字符串持久化为当前模型。
	bad := env.request("POST", "/v1/models/select", auth, `{"model":"not-registered"}`, nil)
	if bad.Code != http.StatusBadRequest {
		t.Fatalf("unregistered selection accepted: %d %s", bad.Code, bad.Body.String())
	}
	// 拒绝响应继续使用统一信封，code 等于 HTTP 状态且 message 为稳定文案。
	if body := decodeEnvelope(t, bad); body.Code != http.StatusBadRequest || body.Message != "model is not available" {
		t.Fatalf("unexpected selection error: %s", bad.Body.String())
	}
	// 选择已注册的 small-model，响应应精确返回新的 current 字段。
	selected := env.request("POST", "/v1/models/select", auth, `{"model":"small-model"}`, nil)
	// 精确断言响应体，防止选择接口额外返回未约定字段。
	const wantSelected = `{"code":0,"message":"ok","data":{"current":"small-model"}}`
	if selected.Code != http.StatusOK || selected.Body.String() != wantSelected {
		t.Fatalf("select model: %d %s", selected.Code, selected.Body.String())
	}
	// 再次读取目录并解码到同一结构，确认选择已被网关保存而非仅影响单次响应。
	rec = env.request("GET", "/v1/models", auth, "", nil)
	if err := json.Unmarshal(decodeEnvelope(t, rec).Data, &catalog); err != nil || catalog.Current != "small-model" {
		t.Fatalf("selection was not saved: %v %s", err, rec.Body.String())
	}

	// 请求省略 model，验证网关自动使用已保存的当前选择 small-model 转发上游。
	chat := env.request("POST", "/v1/chat/completions", auth,
		`{"messages":[{"role":"user","content":"hi"}]}`, nil)
	// 上游收到的 model 必须是 small-model，否则说明选择未被聊天链路采用。
	if chat.Code != http.StatusOK || forwardedModel != "small-model" {
		t.Fatalf("chat did not use selected model: %d model=%q %s", chat.Code, forwardedModel, chat.Body.String())
	}
}
