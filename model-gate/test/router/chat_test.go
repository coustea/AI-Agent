// chat_test.go 验证 Chat 入口按模型配置的上下文预算拦截输入、校验模型工具能力，
// 将统一思考模式按模型参数编译为上游字段并防止内部预算字段泄漏。
package router_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/provider"
	"go.uber.org/zap"
)

// TestChatRejectsInputOverBudget 验证超过模型配置预算的请求在调用上游前被拒绝。
func TestChatRejectsInputOverBudget(t *testing.T) {
	// 用原子标记记录上游是否被触达，避免上游 handler 与测试读取之间的数据竞态。
	var called atomic.Bool
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 上游一旦被调用即置位并返回合法 JSON，用于暴露本应提前拦截的请求。
		called.Store(true)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"choices":[]}`)
	}))
	defer upstream.Close()
	// 构建代理测试环境并创建用户 Key，使请求经过鉴权与上下文预算计算。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "budget", 0)
	// small-model 上下文窗口为 1000，4000 字符输入叠加 max_output_tokens=100 必然超出输入预算。
	body := fmt.Sprintf(`{"model":"small-model","max_output_tokens":100,"messages":[{"role":"user","content":"%s"}]}`, strings.Repeat("x", 4000))
	// 携带 X-Run-ID 发起聊天，用于验证预算拒绝不会写入任何 Usage 记录。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, map[string]string{"X-Run-ID": "run-budget"})
	// 预算拒绝需返回 400 且错误文案包含 exceed input budget，便于调用方识别原因。
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "exceed input budget") {
		t.Fatalf("unexpected budget response: %d %s", rec.Code, rec.Body.String())
	}
	// 上游标记为 false 证明预算校验发生在转发之前，没有浪费上游调用。
	if called.Load() {
		t.Fatal("over-budget request reached upstream")
	}
	// 被拒请求不得写入 Usage 记录，以免未执行调用被计入计量或账单。
	if rows := usageRows(t, env); len(rows) != 0 {
		t.Fatalf("rejected budget request created usage rows: %+v", rows)
	}
}

// TestChatCompilesReasoningModes 验证四种规范思考模式按模型参数精确写入上游字段：
// off 必须关闭 thinking，启用档位同时开启 thinking 并写入对应 reasoning_effort。
func TestChatCompilesReasoningModes(t *testing.T) {
	for _, tc := range []struct {
		name, reasoning, wantType, wantEffort string
	}{
		{name: "off", reasoning: "off", wantType: "disabled"},
		{name: "low", reasoning: "low", wantType: "enabled", wantEffort: "low"},
		{name: "high", reasoning: "high", wantType: "enabled", wantEffort: "high"},
		{name: "max", reasoning: "max", wantType: "enabled", wantEffort: "max"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var forwarded map[string]json.RawMessage
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// 解析实际收到的请求体字段，并返回带 usage 的合法响应让流程完成。
				body, _ := io.ReadAll(r.Body)
				_ = json.Unmarshal(body, &forwarded)
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
			}))
			defer upstream.Close()
			// 创建测试环境与 API Key，进入真实模型路由与思考字段编译逻辑。
			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, _ := env.createKey(userAlice, "thinking", 0)
			// 客户端只发送公共 reasoning 模式与 max_output_tokens，由网关编译成上游字段。
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
				fmt.Sprintf(`{"model":"thinking-model","max_output_tokens":2048,"messages":[{"role":"user","content":"hi"}],"reasoning":%q}`, tc.reasoning), nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
			}
			if string(forwarded["model"]) != `"thinking-model"` {
				t.Fatalf("upstream model = %s", forwarded["model"])
			}
			var thinking map[string]string
			if err := json.Unmarshal(forwarded["thinking"], &thinking); err != nil || thinking["type"] != tc.wantType {
				t.Fatalf("thinking mapping missing for %s: %s", tc.reasoning, encodeFields(t, forwarded))
			}
			if tc.wantEffort == "" {
				if _, exists := forwarded["reasoning_effort"]; exists {
					t.Fatalf("disabled thinking must omit reasoning_effort: %s", encodeFields(t, forwarded))
				}
			} else if string(forwarded["reasoning_effort"]) != fmt.Sprintf("%q", tc.wantEffort) {
				t.Fatalf("reasoning_effort mismatch for %s: %s", tc.reasoning, encodeFields(t, forwarded))
			}
			for _, forbidden := range []string{"context_window", "reasoning", "max_output_tokens"} {
				if _, ok := forwarded[forbidden]; ok {
					t.Fatalf("public or budget field leaked upstream %q: %s", forbidden, encodeFields(t, forwarded))
				}
			}
			if string(forwarded["max_tokens"]) != "2048" {
				t.Fatalf("caller output limit not applied as max_tokens: %s", encodeFields(t, forwarded))
			}
		})
	}
}

// TestChatRejectsInvalidReasoningModes 验证缺失、空白、未知或旧档位模式均在上游调用前返回 400。
func TestChatRejectsInvalidReasoningModes(t *testing.T) {
	for _, tc := range []struct {
		name, body, wantErr string
	}{
		{
			name:    "missing",
			body:    `{"model":"thinking-model","messages":[{"role":"user","content":"hi"}]}`,
			wantErr: "reasoning is required",
		},
		{
			name:    "empty",
			body:    `{"model":"thinking-model","messages":[{"role":"user","content":"hi"}],"reasoning":""}`,
			wantErr: "reasoning is required",
		},
		{
			name:    "legacy xhigh",
			body:    `{"model":"thinking-model","messages":[{"role":"user","content":"hi"}],"reasoning":"xhigh"}`,
			wantErr: "unsupported reasoning mode",
		},
		{
			name:    "legacy medium",
			body:    `{"model":"thinking-model","messages":[{"role":"user","content":"hi"}],"reasoning":"medium"}`,
			wantErr: "unsupported reasoning mode",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstreamCalled := false
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				upstreamCalled = true
				w.WriteHeader(http.StatusOK)
			}))
			defer upstream.Close()
			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, _ := env.createKey(userAlice, "invalid-reasoning", 0)
			// 直接走 serve，避免测试夹具自动补齐 off 掩盖缺失模式的严格校验。
			rec := env.serve("POST", "/v1/chat/completions", "Bearer "+apiKey, tc.body, nil)
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), tc.wantErr) || upstreamCalled {
				t.Fatalf("expected 400 %q without upstream call, got %d %s", tc.wantErr, rec.Code, rec.Body.String())
			}
		})
	}
}

// TestChatRejectsMissingCapability 验证纯文本模型携带图片内容块时在调用上游前返回 400。
func TestChatRejectsMissingCapability(t *testing.T) {
	// 标记上游是否被触达，请求被视觉能力校验拒绝时应保持 false。
	upstreamCalled := false
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		upstreamCalled = true
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()
	// 创建测试环境与 API Key；small-model 为纯文本模型（Vision=false），携带图片应在转发前被拒。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "capabilities", 0)
	body := `{"model":"small-model","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.com/a.png"}}]}]}`
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, nil)
	if rec.Code != http.StatusBadRequest || upstreamCalled {
		t.Fatalf("unsupported image request was not rejected: %d %s", rec.Code, rec.Body.String())
	}
}

// TestChatContextHeaderBudgetErrorCodeAndSSE 验证成功响应暴露上下文位置事实且结构完整，
// 流式响应保留 SSE 结束标记，预算拒绝携带稳定的 context_length_exceeded 错误码。
func TestChatContextHeaderBudgetErrorCodeAndSSE(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 上游依据请求体是否含 "stream":true 分别返回 JSON 或 SSE，覆盖同一模型的两条响应路径。
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), `"stream":true`) {
			// 流式请求返回最小 SSE 与 [DONE]，供客户端断言响应保留流式格式。
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"id\":\"x\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
			return
		}
		// 非流式请求返回带 usage 的合法聊天响应。
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
	}))
	defer upstream.Close()
	// 创建环境与 API Key，small-model 上下文窗口 1000、最大输出 100。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "context-contract", 0)

	// 非流式请求验证成功响应暴露上下文位置事实头。
	body := `{"model":"small-model","max_output_tokens":100,"messages":[{"role":"user","content":"hi"}]}`
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, nil)
	// 请求应成功，才能继续检查上下文事实头。
	if rec.Code != http.StatusOK {
		t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
	}
	// X-ModelGate-Context 是 JSON 头，字段描述本次输入占用、预算上限、模型上下文窗口与分桶明细。
	var contextFacts struct {
		InputTokens   int `json:"input_tokens"`
		InputBudget   int `json:"input_budget"`
		ContextWindow int `json:"context_window"`
		Breakdown     *struct {
			User int `json:"user"`
		} `json:"breakdown"`
	}
	// 头缺失或非 JSON 直接导致测试失败，保护调用方可观测性契约。
	if err := json.Unmarshal([]byte(rec.Header().Get("X-ModelGate-Context")), &contextFacts); err != nil {
		t.Fatalf("parse context header: %v", err)
	}
	// 输入与预算必须为正，上下文窗口固定等于注册的 small-model=1000。
	if contextFacts.InputTokens <= 0 || contextFacts.InputBudget <= 0 || contextFacts.ContextWindow != 1000 || contextFacts.Breakdown == nil || contextFacts.Breakdown.User <= 0 {
		t.Fatalf("unexpected context facts: %+v", contextFacts)
	}

	// 验证 GET /v1/models 暴露 input_budget。
	modelsRec := env.request("GET", "/v1/models", "Bearer "+apiKey, "", nil)
	if modelsRec.Code != http.StatusOK || !strings.Contains(modelsRec.Body.String(), `"input_budget"`) {
		t.Fatalf("models response missing input_budget: %d %s", modelsRec.Code, modelsRec.Body.String())
	}

	// 验证 POST /v1/context/estimate：正常估算、超预算不拒单（exceeds=true）、未鉴权 401、不产生 Usage 记录。
	beforeUsage := len(usageRows(t, env))
	estRec := env.request("POST", "/v1/context/estimate", "Bearer "+apiKey, `{"model":"small-model","messages":[{"role":"user","content":"hi"}]}`, nil)
	if estRec.Code != http.StatusOK {
		t.Fatalf("estimate failed: %d %s", estRec.Code, estRec.Body.String())
	}
	var estResp struct {
		Code int `json:"code"`
		Data struct {
			Model         string `json:"model"`
			InputTokens   int    `json:"input_tokens"`
			InputBudget   int    `json:"input_budget"`
			ContextWindow int    `json:"context_window"`
			Exceeds       bool   `json:"exceeds"`
			Breakdown     struct {
				User int `json:"user"`
			} `json:"breakdown"`
		} `json:"data"`
	}
	if err := json.Unmarshal(estRec.Body.Bytes(), &estResp); err != nil || estResp.Code != 0 {
		t.Fatalf("unexpected estimate envelope: %s %v", estRec.Body.String(), err)
	}
	if estResp.Data.Model != "small-model" || estResp.Data.InputTokens <= 0 || estResp.Data.InputBudget <= 0 || estResp.Data.ContextWindow != 1000 || estResp.Data.Exceeds || estResp.Data.Breakdown.User <= 0 {
		t.Fatalf("unexpected estimate data: %+v", estResp.Data)
	}
	overEstBody := fmt.Sprintf(`{"model":"small-model","messages":[{"role":"user","content":"%s"}]}`, strings.Repeat("x", 4000))
	overEstRec := env.request("POST", "/v1/context/estimate", "Bearer "+apiKey, overEstBody, nil)
	if overEstRec.Code != http.StatusOK || !strings.Contains(overEstRec.Body.String(), `"exceeds":true`) {
		t.Fatalf("over-budget estimate must return 200 with exceeds=true: %d %s", overEstRec.Code, overEstRec.Body.String())
	}
	unauthEstRec := env.request("POST", "/v1/context/estimate", "", `{"messages":[{"role":"user","content":"hi"}]}`, nil)
	if unauthEstRec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 for unauthenticated estimate, got %d", unauthEstRec.Code)
	}
	if afterUsage := len(usageRows(t, env)); afterUsage != beforeUsage {
		t.Fatalf("estimate endpoint must not write usage_records: before=%d after=%d", beforeUsage, afterUsage)
	}

	// 流式请求继续使用同一 Key 与模型，验证上下文头与流式响应共存。
	streamBody := `{"model":"small-model","max_output_tokens":100,"stream":true,"messages":[{"role":"user","content":"hi"}]}`
	streamRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, streamBody, nil)
	if streamRec.Code != http.StatusOK {
		t.Fatalf("stream chat failed: %d %s", streamRec.Code, streamRec.Body.String())
	}
	// 流式成功时也必须输出上下文事实头，不能因响应类型切换而丢失。
	if streamRec.Header().Get("X-ModelGate-Context") == "" {
		t.Fatal("stream response missing context header")
	}
	// [DONE] 原样存在表示流式响应未被改写为 JSON 错误体，关键结束标记保留。
	if !strings.Contains(streamRec.Body.String(), "data: [DONE]") {
		t.Fatalf("stream body was rewritten: %s", streamRec.Body.String())
	}

	// 构造超预算输入，验证预算拒绝响应的稳定错误码契约。
	overBody := fmt.Sprintf(`{"model":"small-model","max_output_tokens":100,"messages":[{"role":"user","content":"%s"}]}`, strings.Repeat("x", 4000))
	overRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, overBody, nil)
	// 超预算请求必须返回 400 拒绝。
	if overRec.Code != http.StatusBadRequest {
		t.Fatalf("expected over-budget 400, got %d %s", overRec.Code, overRec.Body.String())
	}
	// 解析 OpenAI 错误体中的 error.code，客户端据此区分预算超限与其他 400。
	var apiErr struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(overRec.Body.Bytes(), &apiErr); err != nil {
		t.Fatalf("parse budget error body: %v", err)
	}
	// 错误码固定为 context_length_exceeded，不得随输入或响应分支变化。
	if apiErr.Error.Code != "context_length_exceeded" {
		t.Fatalf("unexpected budget error code: %s", overRec.Body.String())
	}
}

// TestChatCompilesEffortReasoningModes 验证 nvidia Super VL 模型的四档 effort 思考映射结果。
func TestChatCompilesEffortReasoningModes(t *testing.T) {
	spec := config.ModelSpec{
		ID:              "nvidia/nemotron-3.5-super-vl-120b-a12b",
		Provider:        provider.NVIDIA,
		Vision:          false,
		ContextWindow:   16384,
		MaxOutputTokens: 2048,
	}
	for _, tc := range []struct{ mode, want string }{
		{"off", "none"},
		{"low", "low"},
		{"high", "high"},
		{"max", "high"},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			encoded, err := provider.Compile(spec, &provider.ChatRequest{
				Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
				Reasoning: tc.mode,
			})
			if err != nil {
				t.Fatalf("compile failed: %v", err)
			}
			var body map[string]any
			if err := json.Unmarshal(encoded, &body); err != nil {
				t.Fatal(err)
			}
			if body["reasoning_effort"] != tc.want {
				t.Fatalf("reasoning_effort = %v, want %q", body["reasoning_effort"], tc.want)
			}
			if _, hasThinking := body["thinking"]; hasThinking {
				t.Fatalf("effort style must not emit thinking field: %s", encoded)
			}
			if body["max_tokens"] != float64(2048) {
				t.Fatalf("max_tokens = %v, want 2048", body["max_tokens"])
			}
		})
	}
}
