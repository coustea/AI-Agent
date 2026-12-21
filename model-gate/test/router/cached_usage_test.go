// cached_usage_test.go 验证缓存 Token 归一化的优先级、非法值忽略、截断以及流式/非流式一致性。
package router_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// TestCachedTokensNormalization 验证非流式聊天响应按固定优先级归一化缓存 Token：
// 非法类型被忽略、结果受输入 Token 上限约束，并同步反映到响应 usage 与数据库 Usage 记录。
func TestCachedTokensNormalization(t *testing.T) {
	// 表驱动覆盖标准字段优先、供应商字段回退顺序、非法值忽略、零值有效与上限截断。
	cases := []struct {
		name   string
		usage  string
		cached int64
	}{
		{
			// 标准字段存在且为 0 时即为有效值，不得被其他供应商字段覆盖。
			name:   "standard zero wins over vendor fields",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":0},"prompt_cache_hit_tokens":7,"cache_read":7}`,
			cached: 0,
		},
		{
			// 标准字段为负数非法，应回退到 input_tokens_details，而不是优先级更低的 prompt_cache_hit_tokens。
			name:   "invalid standard falls back to input details",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":-1},"input_tokens_details":{"cached_tokens":4},"prompt_cache_hit_tokens":9}`,
			cached: 4,
		},
		{
			// input_tokens_details 优先级高于 prompt_cache_hit_tokens 及其他供应商字段。
			name:   "input details precedes prompt cache hit",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"input_tokens_details":{"cached_tokens":3},"prompt_cache_hit_tokens":5,"cache_read_input_tokens":6,"cache_read":7}`,
			cached: 3,
		},
		{
			// prompt_cache_hit_tokens 优先于 cache_read_input_tokens 与 cache_read。
			name:   "prompt cache hit precedes read input",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_cache_hit_tokens":5,"cache_read_input_tokens":6,"cache_read":7}`,
			cached: 5,
		},
		{
			// cache_read_input_tokens 优先于最后的 cache_read 兜底字段。
			name:   "cache read input precedes cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"cache_read_input_tokens":2,"cache_read":7}`,
			cached: 2,
		},
		{
			// 仅有 cache_read 时作为最低优先级兜底取值。
			name:   "cache read fallback",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"cache_read":2}`,
			cached: 2,
		},
		{
			// 字符串、布尔、负数、浮点等非法缓存字段全部忽略，最终落到合法 cache_read=2 且调用不失败。
			name:   "invalid cache fields ignored without failing call",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":"5"},"input_tokens_details":{"cached_tokens":true},"prompt_cache_hit_tokens":-3,"cache_read_input_tokens":4.5,"cache_read":2}`,
			cached: 2,
		},
		{
			// 所有缓存字段缺失时默认归零，而不是报错或透传缺失值。
			name:   "no cache fields defaults to zero",
			usage:  `{"prompt_tokens":10,"completion_tokens":2}`,
			cached: 0,
		},
		{
			// cached=9 超过 prompt_tokens=4，必须截断到输入 Token 数，满足缓存 Token 不得超过输入总量的持久化不变量。
			name:   "cached tokens clamped to input tokens",
			usage:  `{"prompt_tokens":4,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":9}}`,
			cached: 4,
		},
		{
			// 多个供应商字段同时存在时只取优先级最高者 3，绝不求和为 12。
			name:   "vendor cache fields are never summed",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_cache_hit_tokens":3,"cache_read_input_tokens":4,"cache_read":5}`,
			cached: 3,
		},
		{
			// 标准字段为布尔 false 属类型非法，应忽略并回退到 cache_read=6。
			name:   "boolean standard ignored falls back to cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":false},"cache_read":6}`,
			cached: 6,
		},
		{
			// 标准字段为浮点 3.5 属类型非法，应忽略并回退到 cache_read=6。
			name:   "float standard ignored falls back to cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":3.5},"cache_read":6}`,
			cached: 6,
		},
	}

	for _, tc := range cases {
		// 每个 usage 形状在独立子测试中完成整条代理与计量链路，确保响应与落库一致。
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// 上游返回携带指定 usage 的合法非流式响应，缓存字段归一化由网关完成。
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, fmt.Sprintf(`{
					"id":"chatcmpl-cache","object":"chat.completion","model":"test-model",
					"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
					"usage":%s
				}`, tc.usage))
			}))
			defer upstream.Close()
			// 构建真实路由器与内存数据库环境，创建 alice 的 Key 以进入鉴权与计量路径。
			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, keyID := env.createKey(userAlice, "cached", 0)

			// 以 Bearer Key 发起非流式聊天，验证从上游响应到客户端与数据库的完整归一化。
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
				`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`, nil)
			// 用例输入均合法，聊天请求失败说明代理或归一化路径异常。
			if rec.Code != http.StatusOK {
				t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
			}
			var body map[string]json.RawMessage
			if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			// 单独解码 usage 为通用 map，便于断言缓存明细字段及输入输出计数。
			var usage map[string]any
			if err := json.Unmarshal(body["usage"], &usage); err != nil {
				t.Fatal(err)
			}
			// 响应必须暴露 prompt_tokens_details.cached_tokens，且等于表驱动期望值。
			details, _ := usage["prompt_tokens_details"].(map[string]any)
			if details == nil || details["cached_tokens"] != float64(tc.cached) {
				t.Fatalf("unexpected normalized cached tokens: %+v", usage)
			}
			// 一次成功调用只应落库一条 Usage 记录，防止重复计量。
			rows := usageRows(t, env)
			if len(rows) != 1 {
				t.Fatalf("expected 1 usage record, got %d", len(rows))
			}
			row := rows[0]
			// 记录状态、来源、缓存值与归属 Key 必须正确，且输入/输出/总 Token 与响应 usage 完全同源。
			if row.Status != model.UsageStatusCompleted || row.UsageSource != model.UsageSourceProvider ||
				row.CachedTokens != tc.cached || row.APIKeyID != keyID ||
				row.InputTokens != int64(usage["prompt_tokens"].(float64)) ||
				row.OutputTokens != int64(usage["completion_tokens"].(float64)) ||
				row.TotalTokens != int64(usage["total_tokens"].(float64)) {
				t.Fatalf("record does not match normalized usage: %+v usage=%+v", row, usage)
			}
		})
	}
}

// TestStreamCachedTokensNormalization 验证流式聊天从末尾 usage chunk 归一化缓存 Token：
// 非法标准值回退到 prompt_cache_hit_tokens、SSE 响应逐字节透传，并落库带 Streaming 标记的已完成记录。
func TestStreamCachedTokensNormalization(t *testing.T) {
	// 标准 cached_tokens=-1 非法，应回退到 prompt_cache_hit_tokens=3，而不是更低优先级的 cache_read_input_tokens=5。
	const usageChunk = `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":-1},"prompt_cache_hit_tokens":3,"cache_read_input_tokens":5}`
	// SSE 含内容 chunk、choices 为空但携带 usage 的结尾 chunk，以及 [DONE] 终止标记。
	upstreamBody := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\n" +
		"data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":" + usageChunk + "}\n\n" +
		"data: [DONE]\n\n"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 上游按 text/event-stream 原样返回预设 SSE，供断言网关逐字节转发。
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, upstreamBody)
	}))
	defer upstream.Close()
	// 构建流式场景的测试环境与 alice 的 API Key。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "stream-cached", 0)

	// 以 stream=true 发起聊天，确保网关走流式转发与结尾 usage 聚合路径。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
	}
	// 流式响应不得被重新序列化，SSE 字节需与上游完全一致以保护增量协议语义。
	if rec.Body.String() != upstreamBody {
		t.Fatalf("SSE data must be forwarded byte-for-byte: %s", rec.Body.String())
	}
	// 流结束后应落库唯一一条已完成记录，缓存值取 3、来源为 provider 且标记 Streaming。
	rows := usageRows(t, env)
	if len(rows) != 1 || rows[0].Status != model.UsageStatusCompleted ||
		rows[0].CachedTokens != 3 || rows[0].UsageSource != model.UsageSourceProvider || !rows[0].Streaming {
		t.Fatalf("unexpected stream record: %+v", rows)
	}
}
