// sse_protocol_test.go 把实时 SSE 观察器作为协议解析器验证：
// 任意分块边界、CRLF、多行 data、EOF 处理、
// 工具调用增量合并、有界缓冲与诚实的 unknown 用量。
package router_test

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// mustJSON 将测试值编码为 JSON 字符串，供构造上游 SSE 帧与基线响应；
// 编码失败说明用例定义不可序列化，直接终止当前测试。
func mustJSON(t *testing.T, value any) string {
	t.Helper()
	// 构造阶段失败时直接失败，避免把空字符串误当成合法 JSON 发送给代理。
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// sseEvent 把单个负载包装成最小合法 SSE 帧（单行 data 加空行分隔符），
// 用于构造不依赖 CRLF 的事件流；负载须为原始 JSON 或 [DONE]。
func sseEvent(payload string) string {
	// 事件必须以空行结束，解析器据此把后续 data 识别为下一事件。
	return "data: " + payload + "\n\n"
}

// fragmentedServer 启动按 chunkSize 固定切分并逐块 Flush 的上游 HTTP 服务，
// 并注册关闭清理；它用于模拟任意网络分块边界，验证 SSE 解析不依赖单次读满整帧。
func fragmentedServer(t *testing.T, raw string, chunkSize int) *httptest.Server {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 声明 SSE 内容类型，让代理走流式转发与事件观察路径。
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		// 按固定字节数切块，覆盖单事件跨越多块与单块包含多事件两种边界。
		for offset := 0; offset < len(raw); offset += chunkSize {
			end := offset + chunkSize
			if end > len(raw) {
				end = len(raw)
			}
			_, _ = io.WriteString(w, raw[offset:end])
			// 每块立即刷出，防止 net/http 缓冲合并后弱化分块边界测试。
			flusher.Flush()
		}
	}))
	// 测试结束时关闭监听端口与后台 goroutine，避免资源泄漏。
	t.Cleanup(upstream.Close)
	return upstream
}

// TestSSEProtocolFramingAcrossNetworkChunks 以 7 字节网络分块发送含 CRLF 多行 data 的流式响应，
// 验证网关逐字节透传 SSE，并且只在流完整结束后写入 provider 来源的 completed Usage（含推理 token）。
func TestSSEProtocolFramingAcrossNetworkChunks(t *testing.T) {
	// 首事件把同一 JSON 拆成多行 data 且使用 CRLF 换行，内容与推理增量都未闭合。
	firstEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\r\n" +
		"data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\",\"reasoning_content\":\"think\"},\"finish_reason\":null}]}\r\n\r\n"
	// 第二事件补齐内容/推理增量并给出 stop，覆盖跨事件累积。
	secondEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\",\"reasoning_content\":\"ing\"},\"finish_reason\":\"stop\"}]}\r\n\r\n"
	// 第三事件是 choices 为空的供应商 usage 分片，携带 completion_tokens_details.reasoning_tokens。
	usageEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15,\"completion_tokens_details\":{\"reasoning_tokens\":2}}}\r\n\r\n"
	// [DONE] 标志流终结，Usage 只能在读取到终结后从 pending 转 completed。
	doneEvent := "data: [DONE]\r\n\r\n"
	// 拼接后的原始字节作为透传等价与 Usage 数值的唯一期望来源。
	raw := firstEvent + secondEvent + usageEvent + doneEvent

	// 7 字节远小于单行 data 长度，强制事件跨多个网络块到达代理。
	upstream := fragmentedServer(t, raw, 7)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-framing", 0)
	// 用 stream:true 请求并把全部事件绑定到固定 X-Run-ID，便于终态查询。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-framing"})
	if rec.Code != http.StatusOK {
		t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
	}
	// 透明转发契约：重写换行或重新编码 JSON 都会导致客户端流内容损坏。
	if rec.Body.String() != raw {
		t.Fatalf("SSE bytes changed during forwarding")
	}
	// 等待流结束后的终态落库。
	row := waitForUsageRow(t, env, "run-sse-framing", model.UsageStatusCompleted)
	// provider 用量应完整保留（含推理 token），且标记为流式完成、不生成 replay 快照。
	if row.UsageSource != "provider" || row.InputTokens != 10 || row.OutputTokens != 5 ||
		row.TotalTokens != 15 || row.ReasoningTokens != 2 || !row.Streaming || row.Replay != nil {
		t.Fatalf("unexpected completed SSE row: %+v", row)
	}
}

// TestSSEMultilineDataAndEOFWithoutNewline 构造多行 data 后缺少尾随换行直接 EOF 的合法事件，
// 验证网关不丢失最后一行，且无供应商 usage 的正常结束流以 estimated 完成计量。
func TestSSEMultilineDataAndEOFWithoutNewline(t *testing.T) {
	// 两行 data 合为一个完整 JSON 事件，结尾没有换行，模拟上游在数据后干净关闭连接。
	raw := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\n" +
		"data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"eof\"},\"finish_reason\":\"stop\"}]}"
	// chunkSize 等于总长度，上游一次写完仍未补换行即正常结束响应。
	upstream := fragmentedServer(t, raw, len(raw))
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-eof", 0)
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-eof"})
	// EOF 前的完整 data 行必须被解析并原样转发，不能因缺少结束换行而被截断。
	if rec.Code != http.StatusOK || rec.Body.String() != raw {
		t.Fatalf("final data line was changed or lost: %d %q", rec.Code, rec.Body.String())
	}
	// 无 provider usage 且流正常终止时，应走估算计量并以 completed 终结。
	row := waitForUsageRow(t, env, "run-sse-eof", model.UsageStatusCompleted)
	// estimated 只允许给出正数估算 token，不能虚构 reasoning token。
	if row.UsageSource != "estimated" || row.OutputTokens <= 0 || row.InputTokens <= 0 ||
		row.ReasoningTokens != 0 {
		t.Fatalf("clean EOF with complete final line should be estimated: %+v", row)
	}
}

// TestSSEInvalidOrTruncatedTailMarksUnknown 覆盖三类 SSE 异常边界：合法 usage 后出现残缺尾事件、
// 非法中间事件被跳过且不阻断后续转发（后续可靠 usage 仍可 completed 结算）、读取中途传输截断；
// 验证残缺/截断流落 unknown 终态与原始字节透传。
func TestSSEInvalidOrTruncatedTailMarksUnknown(t *testing.T) {
	// 复用一条完整可靠的 provider usage 事件，便于分别在其前后制造不同异常。
	validUsage := sseEvent(`{"id":"s1","object":"chat.completion.chunk","created":1,"model":"test-model","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`)

	t.Run("invalid final event after provider usage is unknown", func(t *testing.T) {
		// 在合法 usage 后追加未闭合 JSON 且无换行收尾，模拟残缺尾事件。
		raw := validUsage + "data: {\"choices\":[{\"delta\":"
		upstream := fragmentedServer(t, raw, 11)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-bad-tail", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-bad-tail"})
		// 残缺尾部仍需原样透传，代理不得吞掉或修正上游已发送字节。
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("invalid tail did not stay raw: %d %q", rec.Code, rec.Body.String())
		}
		// 尾部无法确认完整，即使先前见过可靠 usage 也必须降级为 unknown 终态。
		row := waitForUsageRow(t, env, "run-sse-bad-tail", model.UsageStatusUnknown)
		// unknown 必须清零先前读到的 provider 数字，避免把不完整流记为可靠用量。
		if row.InputTokens != 0 || row.OutputTokens != 0 || row.UsageSource != "unknown" {
			t.Fatalf("invalid tail must not keep earlier provider usage: %+v", row)
		}
	})

	t.Run("invalid middle event does not interrupt forwarding", func(t *testing.T) {
		// 中间插入非 JSON 事件，后面仍有合法 usage 与 [DONE]，验证坏事件可被跳过且不终止解析。
		raw := "data: {not-json}\n\n" + validUsage + "data: [DONE]\n\n"
		upstream := fragmentedServer(t, raw, 5)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-bad-middle", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-bad-middle"})
		// 非法中间事件只能被计量解析器忽略，代理必须继续原样转发全部字节。
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("invalid event interrupted forwarding: %d", rec.Code)
		}
		// 后续可靠 usage 与正常 DONE 存在时，最终仍应完成结算。
		row := waitForUsageRow(t, env, "run-sse-bad-middle", model.UsageStatusCompleted)
		// 终态采用后来出现的 provider 数值，坏事件本身不贡献 Token。
		if row.UsageSource != "provider" || row.InputTokens != 10 || row.OutputTokens != 4 {
			t.Fatalf("later reliable provider usage should complete: %+v", row)
		}
	})

	t.Run("upstream read error after usage and DONE is unknown", func(t *testing.T) {
		// 用原始 TCP 上游写出合法 usage 与 [DONE] 后不发送 chunked 终止块，制造真实传输截断。
		raw := validUsage + "data: [DONE]\n\n"
		upstreamURL := truncatedSSEUpstream(t, raw)
		env := newProxyEnv(t, upstreamURL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-truncated", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-truncated"})
		// 上游已提交 200 响应头，传输截断不能在网关侧改写成新的错误状态码。
		if rec.Code != http.StatusOK {
			t.Fatalf("upstream truncation should preserve already-sent status: %d", rec.Code)
		}
		// 传输层未确认完整结束，即便内容中出现 usage 也必须是 unknown 终态。
		row := waitForUsageRow(t, env, "run-sse-truncated", model.UsageStatusUnknown)
		// 截断流不得保留任何 provider Token 数值。
		if row.InputTokens != 0 || row.OutputTokens != 0 {
			t.Fatalf("transport truncation must not keep provider usage: %+v", row)
		}
	})
}

// truncatedSSEUpstream 返回原始 TCP 服务，写出合法分块 SSE 字节
// 后直接关闭、不发送终止的零长度块，
// 让客户端在读到有效数据后产生真实的 unexpected EOF。
func truncatedSSEUpstream(t *testing.T, chunks ...string) string {
	t.Helper()
	// 监听本地随机端口，直接手写 HTTP chunked 响应以精确控制终止块缺失。
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	// 清理监听器，避免测试结束端口与 accept goroutine 泄漏。
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		// 读取并丢弃代理发出的完整请求，保证响应写入不会打断客户端发送。
		request, err := http.ReadRequest(bufio.NewReader(conn))
		if err != nil {
			return
		}
		_, _ = io.Copy(io.Discard, request.Body)
		_ = request.Body.Close()
		// 声明 200 与 chunked 响应；故意不写最终 0 长度块，让连接关闭被客户端视为截断错误。
		_, _ = io.WriteString(conn, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
		// 逐段写成合法 HTTP chunk，每块长度以十六进制编码，确保客户端已收到真实 SSE 数据。
		for _, chunk := range chunks {
			// 空片段没有可发送字节，跳过以免误写出提前终止流的 0\r\n 块。
			if chunk == "" {
				continue
			}
			_, _ = fmt.Fprintf(conn, "%x\r\n%s\r\n", len(chunk), chunk)
		}
		// 故意省略 "0\r\n\r\n"。
	}()
	// 返回可直接配置为 provider BaseURL 的 HTTP 地址。
	return "http://" + listener.Addr().String()
}

// TestSSEToolCallDeltasAreMergedForEstimation 对比流式分片工具调用与非流式等价响应，
// 验证估算器按 tool_calls.index 合并增量与 arguments，不重复计数，且估算结果不虚构推理或缓存 token。
func TestSSEToolCallDeltasAreMergedForEstimation(t *testing.T) {
	// 20 KiB 参数强制跨越多个 delta，覆盖大参数拼接与去重。
	bigArgs := `{"payload":"` + strings.Repeat("a", 20000) + `"}`
	// 非流式基线最终应合并出的完整 tool_calls 列表，作为流式估算的等价对照。
	finalCalls := []any{
		map[string]any{"id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `{"topic":"gmp","limit":3}`}},
		map[string]any{"id": "call_def", "type": "function", "function": map[string]any{"name": "calc", "arguments": `{"x":1}`}},
		map[string]any{"id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs}},
	}
	// 首个 delta 建立索引 0/1 并只给参数前缀，同时包含内容与推理片段。
	firstDelta := map[string]any{
		"role":              "assistant",
		"content":           "hello ",
		"reasoning_content": "think ",
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `{"topic":`}},
			map[string]any{"index": 1, "id": "call_def", "type": "function", "function": map[string]any{"name": "calc", "arguments": `{"x":`}},
		},
	}
	// 第二 delta 继续索引 0/1 的参数（重复 id/name 检验去重），并引入大参数索引 2 的首段。
	secondDelta := map[string]any{
		"content":           "world",
		"reasoning_content": "hard",
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `"gmp","limit":3}`}},
			map[string]any{"index": 1, "function": map[string]any{"arguments": `1}`}},
			map[string]any{"index": 2, "id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs[:100]}},
		},
	}
	// 第三 delta 索引 1 缺席，索引 0 仅重复元数据且参数为空，索引 2 补完剩余大参数，检验无字段增量与空参数不破坏合并。
	thirdDelta := map[string]any{
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": ""}},
			map[string]any{"index": 2, "id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs[100:]}},
		},
	}
	// 三个 delta 依次封装为 SSE 分片并以 [DONE] 结束，finish_reason=tool_calls 表明工具调用流完成。
	raw := sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": firstDelta, "finish_reason": nil}}})) +
		sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": secondDelta, "finish_reason": nil}}})) +
		sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": thirdDelta, "finish_reason": "tool_calls"}}})) +
		"data: [DONE]\n\n"
	// 等价非流式响应包含最终合并后的内容、推理与 tool_calls，用于证明两条估算路径对同一语义产出相同 Token 数。
	baseline := mustJSON(t, map[string]any{
		"id": "base", "object": "chat.completion", "model": "test-model",
		"choices": []any{map[string]any{
			"index": 0,
			"message": map[string]any{
				"role": "assistant", "content": "hello world", "reasoning_content": "think hard",
				"tool_calls": finalCalls,
			},
			"finish_reason": "tool_calls",
		}},
	})

	// 同一上游按请求是否 stream 分流，分别返回原始 SSE 流或等价非流式 JSON。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]json.RawMessage
		_ = json.NewDecoder(r.Body).Decode(&body)
		if string(body["stream"]) == "true" {
			// 流式分支原样写出预构造 SSE，代理应完整透传。
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, raw)
			return
		}
		// 非流式分支返回标准 JSON，两者各自由网关估算 Usage。
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, baseline)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-tools", 0)

	// 发起流式工具调用请求，校验原始 SSE 未被改写。
	streamRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-tools"})
	if streamRec.Code != http.StatusOK || streamRec.Body.String() != raw {
		t.Fatalf("stream tool call response changed: %d", streamRec.Code)
	}
	// 发起非流式基线请求，获取等价完整消息的估算 Token。
	baseRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-base-tools"})
	if baseRec.Code != http.StatusOK {
		t.Fatalf("baseline non-stream request failed: %d %s", baseRec.Code, baseRec.Body.String())
	}
	streamRow := waitForUsageRow(t, env, "run-sse-tools", model.UsageStatusCompleted)
	baseRow := waitForUsageRow(t, env, "run-base-tools", model.UsageStatusCompleted)
	// 两条响应都无 usage 字段，均应落入 estimated 来源。
	if streamRow.UsageSource != "estimated" || baseRow.UsageSource != "estimated" {
		t.Fatalf("both tool-call responses should be estimated: stream=%+v base=%+v", streamRow, baseRow)
	}
	// 若按分片逐条累加 arguments，流式 output_tokens 会远高于基线；相等证明按索引合并后再估算。
	if streamRow.OutputTokens <= 0 || streamRow.OutputTokens != baseRow.OutputTokens {
		t.Fatalf("fragmented tool-call structure was double counted: stream=%d base=%d",
			streamRow.OutputTokens, baseRow.OutputTokens)
	}
	// estimated 来源不能冒充供应商上报的 reasoning/cached 计数。
	if streamRow.ReasoningTokens != 0 || streamRow.CachedTokens != 0 {
		t.Fatalf("estimated usage must not claim reasoning/cached provider counts: %+v", streamRow)
	}
}

// TestSSEBufferLimitWithoutDroppingRawData 验证超过 SSE 解析缓冲上限时仍原样透传上游字节，
// 并区分“溢出后重新同步到可靠 provider usage”和“无 provider usage 则降级 unknown”两种计量结果。
func TestSSEBufferLimitWithoutDroppingRawData(t *testing.T) {
	// 构造超过 4 MiB 单行上限的单个 JSON data 行，触发 SSE 单行缓冲溢出并丢弃该事件。
	content := strings.Repeat("x", maxSSEEventProbeSize)
	chunk := mustJSON(t, map[string]any{
		"id": "big", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
		"choices": []any{map[string]any{"index": 0, "delta": map[string]any{"content": content}, "finish_reason": "stop"}},
	})
	// 溢出事件后的合法 provider usage，用于检验解析器能否在丢弃超大帧后恢复同步。
	const usageEvent = "data: {\"id\":\"s1\",\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n"
	t.Run("oversized event is discarded but later provider usage is trusted", func(t *testing.T) {
		// 先发超大事件再发合法 usage 与 [DONE]，覆盖溢出后重新同步到可靠用量。
		raw := sseEvent(chunk) + usageEvent + "data: [DONE]\n\n"
		// 32 KiB 分块让超大事件跨多个读缓冲，同时保持测试转发速度。
		upstream := fragmentedServer(t, raw, 32<<10)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-limit-resync", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-limit-resync"})
		// 解析缓冲上限只影响计量，绝不能截断或丢弃面向客户端的原始 SSE 字节。
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("oversized SSE event was dropped or altered: status=%d body_bytes=%d want=%d", rec.Code, rec.Body.Len(), len(raw))
		}
		// 超大事件被丢弃后，后续完整 usage 仍应可信并正常完成该 Run。
		row := waitForUsageRow(t, env, "run-sse-limit-resync", model.UsageStatusCompleted)
		// 最终结算完全采用后一条 provider usage 的 1/1/2 数值。
		if row.UsageSource != "provider" || row.InputTokens != 1 || row.OutputTokens != 1 || row.TotalTokens != 2 {
			t.Fatalf("later valid provider usage should survive an overflowed event: %+v", row)
		}
	})
	t.Run("valid event followed by oversized event without provider usage stays unknown", func(t *testing.T) {
		// 先构造一个含 partial content 的合法事件，理论上可支撑估算。
		validChunk := sseEvent(mustJSON(t, map[string]any{
			"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
			"choices": []any{map[string]any{"index": 0, "delta": map[string]any{"content": "partial"}, "finish_reason": nil}},
		}))
		// 合法事件之后紧跟超大事件且无任何 provider usage，验证丢弃超大帧会使估算失效。
		raw := validChunk + sseEvent(chunk) + "data: [DONE]\n\n"
		upstream := fragmentedServer(t, raw, 32<<10)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-limit-no-usage", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-limit-no-usage"})
		// 再次确认超大流完整透传，客户端不能感知计量缓冲丢弃。
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("oversized SSE event was dropped or altered: status=%d", rec.Code)
		}
		// 超大帧中的 content 无法统计，不能沿用之前片段做估算，终态只能是 unknown。
		row := waitForUsageRow(t, env, "run-sse-limit-no-usage", model.UsageStatusUnknown)
		// unknown 必须清零所有 Token 字段并标记来源 unknown，避免低估已输出内容。
		if row.InputTokens != 0 || row.OutputTokens != 0 || row.UsageSource != model.UsageSourceUnknown {
			t.Fatalf("overflow must invalidate estimation even with earlier valid events: %+v", row)
		}
	})
}

// maxSSEEventProbeSize 刻意大于解析器的 4 MiB 单行缓冲上限，
// 让测试构造的单行 data 触发单行溢出，同时保持回归测试运行快速。
const maxSSEEventProbeSize = 4<<20 + 1024
