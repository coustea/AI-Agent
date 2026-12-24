// usage_lifecycle_test.go 验证 unknown 终态、同步写库顺序、客户端取消落库与写库失败时的失败策略。
package router_test

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"gorm.io/gorm"
)

// isUsageRecordStatement 判断 GORM 语句是否针对 UsageRecord 模型或 usage_records 表，
// 作为测试注入回调的过滤条件，避免故障注入误伤 API Key、用户等其他表的写入。
func isUsageRecordStatement(tx *gorm.DB) bool {
	// 缺少 Statement 时无法识别目标表，交由 GORM 按正常路径处理。
	if tx.Statement == nil {
		return false
	}
	// 优先按模型类型匹配，覆盖 ORM Create/Update 路径。
	if _, ok := tx.Statement.Model.(*model.UsageRecord); ok {
		return true
	}
	// 模型未设置时按表名兜底，确保只拦截 Usage 表写入。
	return tx.Statement.Table == "usage_records"
}

// assertUnknownRunUsage 通过 GET /v1/usage/runs/{runID} 查询单个 Run 的 Usage 汇总，
// 断言其仅有 1 个 unknown 调用、input_tokens/total_tokens 为 null 且 cached_tokens 为 0，
// 用于验证 unknown 终态在读侧的统一表现。
func assertUnknownRunUsage(t *testing.T, env *testEnv, runID string) {
	t.Helper()
	// 使用 Alice 的 JWT 访问 Run 汇总查询接口。
	rec := env.request("GET", "/v1/usage/runs/"+runID, env.jwtAuth(userAlice), "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("query run usage: %d %s", rec.Code, rec.Body.String())
	}
	summary := decodeObject(t, rec.Body.Bytes())
	// unknown 计入 model_calls/unknown_calls，但 complete=false、来源 unknown；
	// 此处校验 input_tokens/total_tokens 序列化为 null 而非 0，cached_tokens 固定为 0。
	if summary["model_calls"] != float64(1) || summary["unknown_calls"] != float64(1) ||
		summary["pending_calls"] != float64(0) || summary["complete"] != false ||
		summary["usage_source"] != "unknown" || summary["input_tokens"] != nil ||
		summary["total_tokens"] != nil || summary["cached_tokens"] != float64(0) {
		t.Fatalf("unexpected unknown run summary: %v", summary)
	}
}

// TestUnknownUsageTerminalStates 覆盖上游非 2xx、连接失败与非 JSON 2xx 三条失败路径，
// 验证请求最终落一条 unknown 终态 Usage，错误体归一化且 Run 聚合一致。
func TestUnknownUsageTerminalStates(t *testing.T) {
	t.Run("upstream non-2xx marks unknown", func(t *testing.T) {
		// 上游返回 503 与原始错误 JSON，检验错误归一化、Run 头回显和 unknown 落库。
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = io.WriteString(w, `{"error":"busy"}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-503", 0)

		// 携带固定 X-Run-ID 发起普通请求，便于直接查库与按 Run 聚合核对。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-503"})
		// 非 2xx 状态保持 503，但错误体必须重写为网关统一 upstream_error 结构。
		if rec.Code != http.StatusServiceUnavailable || rec.Body.String() != `{"error":{"message":"busy","type":"upstream_error"}}` {
			t.Fatalf("upstream error was not normalized: %d %s", rec.Code, rec.Body.String())
		}
		// 错误响应仍回显调用方请求的 Run 标识，便于客户端串联请求。
		if rec.Header().Get("X-Run-ID") != "run-unknown-503" {
			t.Fatalf("run header not echoed on error: %v", rec.Header())
		}
		rows := usageRows(t, env)
		// 失败请求必须恰好落一条 unknown 记录，且所有 Token 计数归零，防止漏记或重复补记。
		if len(rows) != 1 || rows[0].Status != model.UsageStatusUnknown ||
			rows[0].UsageSource != model.UsageSourceUnknown ||
			rows[0].InputTokens != 0 || rows[0].OutputTokens != 0 || rows[0].TotalTokens != 0 ||
			rows[0].CachedTokens != 0 || rows[0].RunID != "run-unknown-503" {
			t.Fatalf("expected unknown terminal record, got %+v", rows)
		}
		assertUnknownRunUsage(t, env, "run-unknown-503")
	})

	t.Run("upstream connection failure marks unknown", func(t *testing.T) {
		// 先启动再立即关闭上游，保留一个必然拒绝连接的 URL 以模拟连接失败。
		upstream := httptest.NewServer(http.NotFoundHandler())
		upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-conn", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-conn"})
		// 无法建立上游连接属于网关上游错误，统一映射为 502。
		if rec.Code != http.StatusBadGateway {
			t.Fatalf("expected 502, got %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		// 连接层失败不产生 Token，仍需留下唯一 unknown 记录。
		if len(rows) != 1 || rows[0].Status != model.UsageStatusUnknown ||
			rows[0].UsageSource != model.UsageSourceUnknown || rows[0].TotalTokens != 0 {
			t.Fatalf("expected unknown terminal record, got %+v", rows)
		}
		assertUnknownRunUsage(t, env, "run-unknown-conn")
	})

	t.Run("non-JSON success marks unknown", func(t *testing.T) {
		// 上游返回 200 但内容是不可解析的 text/plain，模拟成功状态下的异常响应体。
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			_, _ = io.WriteString(w, "plain")
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-plain", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-plain"})
		// 非 JSON 成功体必须原样返回客户端，不能因无法计量而改变转发语义。
		if rec.Code != http.StatusOK || rec.Body.String() != "plain" {
			t.Fatalf("plain response changed: %d %q", rec.Code, rec.Body.String())
		}
		// HTTP 虽成功但缺少可计量响应，Run 汇总也必须体现 unknown 终态。
		assertUnknownRunUsage(t, env, "run-unknown-plain")
	})
}

// TestSSEUsageStaysPendingUntilStreamCompletes 使用阻塞的上游 SSE 流验证：
// 即使流中已收到 usage 分片也必须保持 pending，只有 [DONE]/流真正结束才转为 completed；
// 同时确保 SSE 帧字节原样透传、不注入 usage_source。
func TestSSEUsageStaysPendingUntilStreamCompletes(t *testing.T) {
	// 预构造含 prompt_tokens_details.cached_tokens 的供应商 usage 分片，检验缓存字段透传与落库。
	const usageChunk = `{"id":"s1","object":"chat.completion.chunk","created":1,"model":"test-model","choices":[],"usage":{"prompt_tokens":12,"completion_tokens":4,"total_tokens":16,"prompt_tokens_details":{"cached_tokens":2}}}`
	// 用 channel 让上游在发出 usage 后暂停，制造客户端可查询的流中窗口。
	release := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		// 先发送普通内容分片，确保 usage 事件不是首帧。
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\"},\"finish_reason\":null}]}\n\n")
		// 第二帧携带 usage 但无流终结信号，提醒实现不能见 usage 就提前 completed。
		_, _ = io.WriteString(w, "data: "+usageChunk+"\n\n")
		// 立即刷出两帧，让客户端在等待期间读到 usage 行。
		flusher.Flush()
		// 上游在发出 usage 分片后阻塞连接，客户端读到分片时记录必须仍是 pending。
		select {
		case <-release:
			// 测试放行后补发 [DONE] 正常结束流。
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
		case <-r.Context().Done():
			// 客户端断开则退出 handler，避免阻塞测试清理。
		}
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL+"/v1", 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-order", 0)
	// 通过真实 httptest.Server 暴露 Gin 引擎，避免 ResponseRecorder 缓冲隐藏流式时序。
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	// 5 秒上限防止阻塞上游或流处理失控导致测试挂死。
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	t.Cleanup(cancel)
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions",
		strings.NewReader(`{"model":"test-model","stream":true,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("X-Run-ID", "run-sse-order")
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("unexpected status: %d", resp.StatusCode)
	}

	// 逐行读取 SSE，等待网关转发含 usage 的帧后停止；此时上游仍阻塞。
	reader := bufio.NewReader(resp.Body)
	var usageLine string
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read SSE before usage chunk: %v", err)
		}
		if strings.Contains(line, `"usage"`) {
			usageLine = line
			break
		}
	}
	// 网关不得向 SSE 帧注入 usage_source，也不得改写或删除 cached_tokens。
	if strings.Contains(usageLine, `"usage_source"`) || !strings.Contains(usageLine, `"cached_tokens":2`) {
		t.Fatalf("SSE usage frame must remain byte-for-byte raw: %q", usageLine)
	}

	// 上游仍阻塞时查询，只能看到 pending；SSE 尚未终结，不能提前完成 Usage。
	queryRec := env.request("GET", "/v1/usage/runs/run-sse-order", env.jwtAuth(userAlice), "", nil)
	if queryRec.Code != http.StatusOK {
		t.Fatalf("query while streaming: %d %s", queryRec.Code, queryRec.Body.String())
	}
	summary := decodeObject(t, queryRec.Body.Bytes())
	// 未终结流应表现为 pending_calls=1、未计入 model_calls、complete=false 且 Token 字段为 null。
	if summary["pending_calls"] != float64(1) || summary["model_calls"] != float64(0) ||
		summary["complete"] != false || summary["input_tokens"] != nil || summary["total_tokens"] != nil {
		t.Fatalf("mid-stream usage must remain pending: %v", summary)
	}

	// 放行上游发送 [DONE]，随后读取剩余响应确认流正常收尾。
	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || !strings.Contains(string(rest), "data: [DONE]") {
		t.Fatalf("stream tail missing DONE: %q %v", rest, err)
	}
	// 等待流终结后记录从 pending 迁到 completed。
	row := waitForUsageRow(t, env, "run-sse-order", model.UsageStatusCompleted)
	// 终态采用 provider 原始 usage 并保留 cached_tokens 明细。
	if row.UsageSource != "provider" || row.InputTokens != 12 || row.OutputTokens != 4 ||
		row.TotalTokens != 16 || row.CachedTokens != 2 {
		t.Fatalf("completed stream usage mismatch: %+v", row)
	}
}

// TestUsagePersistedWhenClientCancels 模拟客户端在读到 usage 事件后、流终结前主动断开，
// 验证上游请求被同步取消，且 Usage 落为 unknown（含 streaming 标记、不生成 replay），不得提前记为 completed。
func TestUsagePersistedWhenClientCancels(t *testing.T) {
	// 上游观察到请求上下文取消后关闭，用来证明客户端断连已传导到上游。
	upstreamCanceled := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		// 先发一个内容分片，随后再发可靠供应商 usage，确保 usage 不是唯一被读到的帧。
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":null}]}\n\n")
		// 已收到可靠供应商 Usage，但流并未终结（没有 DONE/EOF）。此时客户端
		// 断开仍必须是 unknown，不能因为见过 usage 字段就提前 completed。
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}}\n\n")
		w.(http.Flusher).Flush()
		// 保持流打开，等待客户端断连引起请求上下文取消。
		<-r.Context().Done()
		// 记录取消已到达上游，供测试在断言 Usage 前同步等待。
		close(upstreamCanceled)
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "client-cancel", 0)
	// 真实 HTTP gateway 让客户端取消通过连接关闭传递到代理和上游。
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	// 可取消上下文用于模拟浏览器/客户端中途取消请求。
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions",
		strings.NewReader(`{"model":"test-model","stream":true,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("X-Run-ID", "run-client-cancel")
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	// 逐行读取到 usage 帧即停止，保持流未读到 DONE 的状态。
	reader := bufio.NewReader(resp.Body)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			_ = resp.Body.Close()
			t.Fatal(err)
		}
		if strings.Contains(line, `"usage"`) {
			break
		}
	}
	// 客户端读到 usage 事件后、收到流的终结信号前主动断开连接。
	cancel()
	_ = resp.Body.Close()

	// 等待上游确认请求已取消，3 秒超时防止取消未传播而挂起。
	select {
	case <-upstreamCanceled:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream request was not canceled")
	}
	// 等待取消后的终态 Usage 落库。
	row := waitForUsageRow(t, env, "run-client-cancel", model.UsageStatusUnknown)
	// 客户端取消属于非正常终结：即使已见 provider usage，来源仍为 unknown、保留 Streaming 标记且 Token 归零、无 replay 快照。
	if row.UsageSource != model.UsageSourceUnknown || !row.Streaming ||
		row.InputTokens != 0 || row.OutputTokens != 0 || row.TotalTokens != 0 || row.Replay != nil {
		t.Fatalf("client cancellation must persist unknown, not estimated usage: %+v", row)
	}
}

// sendChatThroughServer 通过真实 httptest.Server 与 HTTP 客户端发送聊天请求，
// 让测试覆盖 net/http 服务器对异常中止、缓冲溢出和响应头提交的真实处理路径。
func sendChatThroughServer(
	t *testing.T, client *http.Client, baseURL, apiKey, runID, body, origin string,
) (*http.Response, []byte, error) {
	t.Helper()
	// 每次请求限制 15 秒，防止异常连接或阻塞响应拖死测试。
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/chat/completions", strings.NewReader(body))
	if err != nil {
		return nil, nil, err
	}
	// 注入鉴权、JSON 内容类型与调用标识，模拟浏览器真实聊天请求。
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Run-ID", runID)
	// 仅在调用方提供 Origin 时设置，用于覆盖 CORS 响应场景。
	if origin != "" {
		req.Header.Set("Origin", origin)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, nil, err
	}
	// 辅助函数负责读完并关闭响应体，避免连接资源泄漏。
	defer resp.Body.Close()
	// 收齐全部响应字节，供调用方断言完整透传或错误体内容。
	data, err := io.ReadAll(resp.Body)
	return resp, data, err
}

// TestTruncatedBufferedUpstreamReturns502AndDropsHeaders 验证真实 HTTP 服务器下，
// 非流式上游中途断流返回 502（不是连接中止或 503），并丢弃上游 2xx 响应头。
func TestTruncatedBufferedUpstreamReturns502AndDropsHeaders(t *testing.T) {
	// 上游声明 Content-Length 4096 并携带缓存/Cookie/代理头，却只写前缀就结束，制造非流式响应截断。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "max-age=3600")
		w.Header().Set("ETag", `"upstream-etag"`)
		w.Header().Set("Set-Cookie", "upstream_session=secret")
		w.Header().Set("X-Upstream", "must-not-leak")
		w.Header().Set("Content-Length", "4096")
		// 上游先提交 200 与响应头，随后 body 长度不足触发客户端读取错误。
		w.WriteHeader(http.StatusOK)
		// 仅写出不完整 JSON 前缀，使读取 Body 时产生截断而非立即返回 200 成功。
		_, _ = io.WriteString(w, `{"choices":[`)
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "truncated-buffered", 0)
	// 真实 HTTP 服务器不会掩盖已提交响应头，若网关在缓冲完成前提前提交上游 200，客户端会立即收到并被本测试捕获。
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	const runID = "run-truncated-buffered"
	// 经真实服务器发非流式请求；若缓冲/取消错误，客户端会看到 transport error 而不是可读 502 响应体。
	resp, data, err := sendChatThroughServer(t, gateway.Client(), gateway.URL, apiKey, runID,
		`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`, "https://agent.example")
	if err != nil {
		t.Fatalf("real server returned transport error instead of buffered 502: %v", err)
	}
	// 截断的上游响应不能被当作成功透传，必须改为网关统一 502 错误体。
	const want = `{"error":{"message":"upstream response interrupted","type":"upstream_error"}}`
	if resp.StatusCode != http.StatusBadGateway || string(data) != want {
		t.Fatalf("truncated buffered response = %d %s, want 502 %s", resp.StatusCode, data, want)
	}
	// 502 错误仍保留网关基线 CORS 与 X-Run-ID 头，便于客户端处理跨域错误。
	for name, wantValue := range map[string]string{
		"Access-Control-Allow-Origin": "*",
		"X-Run-ID":                    runID,
	} {
		if got := resp.Header.Get(name); got != wantValue {
			t.Fatalf("gateway baseline header %s = %q, want %q", name, got, wantValue)
		}
	}
	if resp.Header.Get("X-Request-ID") == "" {
		t.Fatal("gateway request ID missing on terminal error")
	}
	// 上游 2xx 透传头（缓存、Cookie、ETag、X-Upstream）与网关上下文头 X-ModelGate-Context 在失败响应中均不得出现，避免缓存或信息泄露。
	for _, name := range []string{"Cache-Control", "ETag", "Set-Cookie", "X-Upstream", "X-ModelGate-Context"} {
		if got := resp.Header.Get(name); got != "" {
			t.Fatalf("stale upstream header %s leaked on 502: %q", name, got)
		}
	}
	// 等待截断请求落 unknown 终态记录，并确认未携带任何推断 Token。
	row := waitForUsageRow(t, env, runID, model.UsageStatusUnknown)
	if row.UsageSource != model.UsageSourceUnknown || row.InputTokens != 0 || row.OutputTokens != 0 {
		t.Fatalf("truncated response must persist unknown usage, got %+v", row)
	}
}

// TestBufferedOverflowKeepsCompleteResponse 验证超过缓冲上限的大响应切换到透传后不会被提前取消，
// 客户端拿到完整原始字节，调用在复制结束后记为 unknown。
func TestBufferedOverflowKeepsCompleteResponse(t *testing.T) {
	// 构造 9 MiB JSON 响应，超过内部 8 MiB 非流式缓冲上限，迫使网关切换为透传。
	payload := `{"data":"` + strings.Repeat("x", 9<<20) + `"}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		// 先提交 200 响应头，后续大响应按已提交头直接透传。
		w.WriteHeader(http.StatusOK)
		flusher := w.(http.Flusher)
		// 切成 64 KiB 块并逐块 Flush，模拟持续输出而非一次性写入，检验流式透传不会提前取消。
		for offset := 0; offset < len(payload); offset += 64 << 10 {
			end := min(offset+64<<10, len(payload))
			if _, err := io.WriteString(w, payload[offset:end]); err != nil {
				return
			}
			flusher.Flush()
		}
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "buffer-overflow-stream", 0)
	// 真实 HTTP gateway 验证缓冲溢出后的透传取消与响应头提交语义。
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	const runID = "run-buffer-overflow"
	// 读取全部响应体，确认客户端获得完整 9 MiB 数据而非截断前缀。
	resp, data, err := sendChatThroughServer(t, gateway.Client(), gateway.URL, apiKey, runID,
		`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`, "")
	if err != nil {
		t.Fatalf("large passthrough response failed: %v", err)
	}
	// 透传路径不能在缓冲上限处取消上游或改写内容，字节长度与内容必须完全一致。
	if resp.StatusCode != http.StatusOK || len(data) != len(payload) || string(data) != payload {
		t.Fatalf("large response was truncated or altered: status=%d got=%d want=%d",
			resp.StatusCode, len(data), len(payload))
	}
	// 超限切换透传后仍保留已提交的 Content-Type 与上下文事实头。
	if resp.Header.Get("Content-Type") != "application/json" || resp.Header.Get("X-ModelGate-Context") == "" {
		t.Fatalf("passthrough response lost committed headers: %v", resp.Header)
	}
	// 大响应未能完整缓冲供计量，复制结束后应落 unknown 终态且不携带推断 Token。
	row := waitForUsageRow(t, env, runID, model.UsageStatusUnknown)
	if row.UsageSource != model.UsageSourceUnknown || row.InputTokens != 0 || row.OutputTokens != 0 {
		t.Fatalf("oversized passthrough must persist unknown usage, got %+v", row)
	}
}

// TestUsageWriteFailureKeepsResponse 通过 GORM 回调注入 Usage 写入失败，验证两条失败策略：
// 终态更新失败保留已生成响应并把记录留在 pending；pending 插入失败则在调用上游前 fail-closed 返回 503。
func TestUsageWriteFailureKeepsResponse(t *testing.T) {
	t.Run("final update failure leaves pending row", func(t *testing.T) {
		// 上游返回带完整 usage 的标准 JSON 响应，用于模拟终态更新失败时仍需返回客户端的成功体。
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-write-fail","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
				"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}
			}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "write-fail-update", 0)
		// 在 GORM Update 前拦截 UsageRecord 更新并注入错误，模拟终态落库失败。
		if err := env.db.Callback().Update().Before("gorm:update").Register("fail_usage_update", func(tx *gorm.DB) {
			// 只让 Usage 更新失败，避免影响同一请求的其他表操作。
			if isUsageRecordStatement(tx) {
				tx.AddError(errors.New("injected update failure"))
			}
		}); err != nil {
			t.Fatal(err)
		}

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-write-fail"})
		// 计量更新失败属于旁路故障，客户端已获得的模型响应必须完整保留。
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total_tokens":14`) {
			t.Fatalf("model response must be preserved: %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		// 此前 pending 插入成功，终态更新失败后该行仍为 pending 且 TotalTokens 保持 0。
		if len(rows) != 1 || rows[0].Status != model.UsageStatusPending || rows[0].TotalTokens != 0 {
			t.Fatalf("failed update must leave pending row: %+v", rows)
		}
		// 读侧必须暴露不完整：pending_calls=1、model_calls=0、complete=false、total_tokens=null。
		query := env.request("GET", "/v1/usage/runs/run-write-fail", env.jwtAuth(userAlice), "", nil)
		summary := decodeObject(t, query.Body.Bytes())
		if summary["pending_calls"] != float64(1) || summary["model_calls"] != float64(0) ||
			summary["complete"] != false || summary["total_tokens"] != nil {
			t.Fatalf("pending row must surface incomplete usage: %v", summary)
		}
	})

	t.Run("pending insert failure stops upstream and returns 503", func(t *testing.T) {
		// 标记上游是否被调用，验证 fail-closed 发生在上游请求之前。
		var called atomic.Bool
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// 任何到达上游的请求都会置位，事后必须保持 false。
			called.Store(true)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-write-fail-insert","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
				"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}
			}`)
		}))
		defer upstream.Close()
		// 捕获 debug 日志，验证 pending 注册失败有明确可观测错误。
		core, logs := observer.New(zap.DebugLevel)
		env := newProxyEnv(t, upstream.URL, 60, zap.New(core))
		apiKey, _ := env.createKey(userAlice, "write-fail-insert", 0)
		// 在 GORM Create 前拦截 UsageRecord 插入并注入错误，模拟 pending 登记失败。
		if err := env.db.Callback().Create().Before("gorm:create").Register("fail_usage_create", func(tx *gorm.DB) {
			// 仅故障注入 Usage 表，保留 API Key 等查询的正常读写。
			if isUsageRecordStatement(tx) {
				tx.AddError(errors.New("injected create failure"))
			}
		}); err != nil {
			t.Fatal(err)
		}

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-write-fail-insert", "X-Call-ID": "call-write-fail"})
		// 无法登记幂等/计量初始状态时不能冒险调用上游，必须返回 503 usage state unavailable。
		if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "usage state unavailable") {
			t.Fatalf("unconfirmed idempotency state must fail closed with 503: %d %s", rec.Code, rec.Body.String())
		}
		// 即使提前失败也必须回显 X-Call-ID/X-Run-ID，便于调用方关联重试与去重。
		if rec.Header().Get("X-Call-ID") != "call-write-fail" || rec.Header().Get("X-Run-ID") != "run-write-fail-insert" {
			t.Fatalf("call headers not echoed: %v", rec.Header())
		}
		// 核心不变量：供应商未被调用，避免产生无法计量/无法幂等的外部计费。
		if called.Load() {
			t.Fatal("provider was called although pending usage could not be registered")
		}
		// 插入失败后数据库不应残留任何 Usage 行，防止半条记录误导统计。
		if rows := usageRows(t, env); len(rows) != 0 {
			t.Fatalf("expected missing usage rows, got %+v", rows)
		}
		// 失败必须记录明确错误日志，方便定位存储故障。
		if len(logs.FilterMessage("register pending usage failed").All()) == 0 {
			t.Fatal("pending insert failure was not logged")
		}
		// 无记录的 Run 查询返回空汇总：调用计数为 0、complete=false、usage_source=unknown。
		query := env.request("GET", "/v1/usage/runs/run-write-fail-insert", env.jwtAuth(userAlice), "", nil)
		summary := decodeObject(t, query.Body.Bytes())
		if summary["model_calls"] != float64(0) || summary["pending_calls"] != float64(0) ||
			summary["complete"] != false || summary["usage_source"] != "unknown" {
			t.Fatalf("missing records must surface as empty unknown summary: %v", summary)
		}
	})
}
