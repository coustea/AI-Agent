// chat_test.go 验证 Chat 入口按模型配置的上下文预算拦截输入、校验模型工具能力，
// 将统一思考模式按档案编译为上游字段并防止内部预算字段泄漏。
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

// TestChatCompilesReasoningAndOmitsUnsupportedControls 验证统一思考模式按档案写入，未映射模式省略且不泄漏上游字段。
func TestChatCompilesReasoningAndOmitsUnsupportedControls(t *testing.T) {
	// 表驱动覆盖已映射 high 与档案未映射的 off、xhigh，wantField 为空表示不得写出 reasoning_effort。
	for _, tc := range []struct {
		name, reasoning string
		wantField       string
	}{
		// high 应映射为上游 reasoning_effort="high"。
		{"enabled", "high", `"high"`},
		// off 未在当前测试档案配置映射，因此不生成 reasoning_effort。
		{"disabled", "off", ""},
		// xhigh 未配置映射，按省略处理而非报错。
		{"unmapped", "xhigh", ""},
	} {
		// 每个模式独立捕获上游转发 JSON，校验模型别名、思考字段与预算字段处理。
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
			// 三种模式均应成功返回，未映射值不应导致请求失败。
			if rec.Code != http.StatusOK {
				t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
			}
			// 公共模型名必须替换为配置的上游模型 upstream-thinking，避免直接按公共名转发。
			if string(forwarded["model"]) != `"upstream-thinking"` {
				t.Fatalf("upstream model = %s", forwarded["model"])
			}
			// 无映射分支既要省略 reasoning_effort，也要确认该字段未被其他路径写入。
			if tc.wantField == "" {
				if _, exists := forwarded["reasoning_effort"]; exists {
					t.Fatalf("unsupported reasoning leaked upstream: %s", encodeFields(t, forwarded))
				}
			} else if string(forwarded["reasoning_effort"]) != tc.wantField {
				// 有映射时字段值需与档案完全一致，保持思考强度语义。
				t.Fatalf("reasoning mapping changed: %s", encodeFields(t, forwarded))
			}
			// context_window、reasoning、max_output_tokens 属于内部预算或调用方协议字段，需编译或剥离后再转发上游。
			for _, forbidden := range []string{"context_window", "reasoning", "max_output_tokens"} {
				if _, ok := forwarded[forbidden]; ok {
					t.Fatalf("public or budget field leaked upstream %q: %s", forbidden, encodeFields(t, forwarded))
				}
			}
			// 仅在 high 用例断言 max_tokens=2048，确认输出上限在启用思考时按调用方要求下发。
			if tc.reasoning == "high" && string(forwarded["max_tokens"]) != "2048" {
				t.Fatalf("caller output limit not applied as max_tokens: %s", encodeFields(t, forwarded))
			}
		})
	}
}

// TestChatRejectsMissingCapability 验证模型未声明的工具在调用上游前拒绝。
func TestChatRejectsMissingCapability(t *testing.T) {
	// 标记上游是否被触达，请求被能力校验拒绝时应保持 false。
	upstreamCalled := false
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		// 上游只需置位并返回 200，测试关注请求是否抵达而非响应内容。
		upstreamCalled = true
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()
	// 创建测试环境与 API Key；small-model 未声明 supports_tools，携带工具应在转发前被拒。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "capabilities", 0)
	// 请求声明 function 工具，用于触发模型能力缺失校验。
	body := `{"model":"small-model","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"f"}}]}`
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, nil)
	// 必须返回 400 且上游未被调用，说明拒绝发生在代理之前。
	if rec.Code != http.StatusBadRequest || upstreamCalled {
		t.Fatalf("unsupported tool request was not rejected: %d %s", rec.Code, rec.Body.String())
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
	// X-ModelGate-Context 是 JSON 头，字段描述本次输入占用、预算上限与模型上下文窗口。
	var contextFacts struct {
		InputTokens   int `json:"input_tokens"`
		InputBudget   int `json:"input_budget"`
		ContextWindow int `json:"context_window"`
	}
	// 头缺失或非 JSON 直接导致测试失败，保护调用方可观测性契约。
	if err := json.Unmarshal([]byte(rec.Header().Get("X-ModelGate-Context")), &contextFacts); err != nil {
		t.Fatalf("parse context header: %v", err)
	}
	// 输入与预算必须为正，上下文窗口固定等于注册的 small-model=1000。
	if contextFacts.InputTokens <= 0 || contextFacts.InputBudget <= 0 || contextFacts.ContextWindow != 1000 {
		t.Fatalf("unexpected context facts: %+v", contextFacts)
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
