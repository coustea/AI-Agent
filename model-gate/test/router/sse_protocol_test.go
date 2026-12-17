// sse_protocol_test.go validates the real-time SSE observer as a protocol
// parser: arbitrary chunk boundaries, CRLF, multi-line data, EOF handling,
// merged tool-call deltas, bounded buffers and honest unknown usage.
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

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
)

func mustJSON(t *testing.T, value any) string {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func sseEvent(payload string) string {
	return "data: " + payload + "\n\n"
}

func fragmentedServer(t *testing.T, raw string, chunkSize int) *httptest.Server {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		for offset := 0; offset < len(raw); offset += chunkSize {
			end := offset + chunkSize
			if end > len(raw) {
				end = len(raw)
			}
			_, _ = io.WriteString(w, raw[offset:end])
			flusher.Flush()
		}
	}))
	t.Cleanup(upstream.Close)
	return upstream
}

func TestSSEProtocolFramingAcrossNetworkChunks(t *testing.T) {
	firstEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\r\n" +
		"data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\",\"reasoning_content\":\"think\"},\"finish_reason\":null}]}\r\n\r\n"
	secondEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\",\"reasoning_content\":\"ing\"},\"finish_reason\":\"stop\"}]}\r\n\r\n"
	usageEvent := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15,\"completion_tokens_details\":{\"reasoning_tokens\":2}}}\r\n\r\n"
	doneEvent := "data: [DONE]\r\n\r\n"
	raw := firstEvent + secondEvent + usageEvent + doneEvent

	upstream := fragmentedServer(t, raw, 7)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-framing", 0)
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-framing"})
	if rec.Code != http.StatusOK {
		t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec.Body.String() != raw {
		t.Fatalf("SSE bytes changed during forwarding")
	}
	row := waitForUsageRow(t, env, "run-sse-framing", database.UsageStatusCompleted)
	if row.UsageSource != "provider" || row.InputTokens != 10 || row.OutputTokens != 5 ||
		row.TotalTokens != 15 || row.ReasoningTokens != 2 || !row.Streaming || row.Replayable {
		t.Fatalf("unexpected completed SSE row: %+v", row)
	}
}

func TestSSEMultilineDataAndEOFWithoutNewline(t *testing.T) {
	raw := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\n" +
		"data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"eof\"},\"finish_reason\":\"stop\"}]}"
	upstream := fragmentedServer(t, raw, len(raw))
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-eof", 0)
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-eof"})
	if rec.Code != http.StatusOK || rec.Body.String() != raw {
		t.Fatalf("final data line was changed or lost: %d %q", rec.Code, rec.Body.String())
	}
	row := waitForUsageRow(t, env, "run-sse-eof", database.UsageStatusCompleted)
	if row.UsageSource != "estimated" || row.OutputTokens <= 0 || row.InputTokens <= 0 ||
		row.ReasoningTokens != 0 {
		t.Fatalf("clean EOF with complete final line should be estimated: %+v", row)
	}
}

func TestSSEInvalidOrTruncatedTailMarksUnknown(t *testing.T) {
	validUsage := sseEvent(`{"id":"s1","object":"chat.completion.chunk","created":1,"model":"test-model","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`)

	t.Run("invalid final event after provider usage is unknown", func(t *testing.T) {
		raw := validUsage + "data: {\"choices\":[{\"delta\":"
		upstream := fragmentedServer(t, raw, 11)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-bad-tail", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-bad-tail"})
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("invalid tail did not stay raw: %d %q", rec.Code, rec.Body.String())
		}
		row := waitForUsageRow(t, env, "run-sse-bad-tail", database.UsageStatusUnknown)
		if row.InputTokens != 0 || row.OutputTokens != 0 || row.UsageSource != "unknown" {
			t.Fatalf("invalid tail must not keep earlier provider usage: %+v", row)
		}
	})

	t.Run("invalid middle event does not interrupt forwarding", func(t *testing.T) {
		raw := "data: {not-json}\n\n" + validUsage + "data: [DONE]\n\n"
		upstream := fragmentedServer(t, raw, 5)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-bad-middle", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-bad-middle"})
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("invalid event interrupted forwarding: %d", rec.Code)
		}
		row := waitForUsageRow(t, env, "run-sse-bad-middle", database.UsageStatusCompleted)
		if row.UsageSource != "provider" || row.InputTokens != 10 || row.OutputTokens != 4 {
			t.Fatalf("later reliable provider usage should complete: %+v", row)
		}
	})

	t.Run("upstream read error after usage and DONE is unknown", func(t *testing.T) {
		raw := validUsage + "data: [DONE]\n\n"
		upstreamURL := truncatedSSEUpstream(t, raw)
		env := newProxyEnv(t, upstreamURL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-truncated", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-truncated"})
		if rec.Code != http.StatusOK {
			t.Fatalf("upstream truncation should preserve already-sent status: %d", rec.Code)
		}
		row := waitForUsageRow(t, env, "run-sse-truncated", database.UsageStatusUnknown)
		if row.InputTokens != 0 || row.OutputTokens != 0 {
			t.Fatalf("transport truncation must not keep provider usage: %+v", row)
		}
	})
}

// truncatedSSEUpstream returns a raw TCP server that writes valid chunked SSE
// bytes and closes without the terminating zero-size chunk, producing a real
// unexpected EOF in the HTTP transport after the client has seen valid data.
func truncatedSSEUpstream(t *testing.T, chunks ...string) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		request, err := http.ReadRequest(bufio.NewReader(conn))
		if err != nil {
			return
		}
		_, _ = io.Copy(io.Discard, request.Body)
		_ = request.Body.Close()
		_, _ = io.WriteString(conn, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
		for _, chunk := range chunks {
			if chunk == "" {
				continue
			}
			_, _ = fmt.Fprintf(conn, "%x\r\n%s\r\n", len(chunk), chunk)
		}
		// Deliberately omit "0\r\n\r\n".
	}()
	return "http://" + listener.Addr().String()
}

func TestSSEToolCallDeltasAreMergedForEstimation(t *testing.T) {
	bigArgs := `{"payload":"` + strings.Repeat("a", 20000) + `"}`
	finalCalls := []any{
		map[string]any{"id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `{"topic":"gmp","limit":3}`}},
		map[string]any{"id": "call_def", "type": "function", "function": map[string]any{"name": "calc", "arguments": `{"x":1}`}},
		map[string]any{"id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs}},
	}
	firstDelta := map[string]any{
		"role":              "assistant",
		"content":           "hello ",
		"reasoning_content": "think ",
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `{"topic":`}},
			map[string]any{"index": 1, "id": "call_def", "type": "function", "function": map[string]any{"name": "calc", "arguments": `{"x":`}},
		},
	}
	secondDelta := map[string]any{
		"content":           "world",
		"reasoning_content": "hard",
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": `"gmp","limit":3}`}},
			map[string]any{"index": 1, "function": map[string]any{"arguments": `1}`}},
			map[string]any{"index": 2, "id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs[:100]}},
		},
	}
	thirdDelta := map[string]any{
		"tool_calls": []any{
			map[string]any{"index": 0, "id": "call_abc", "type": "function", "function": map[string]any{"name": "lookup", "arguments": ""}},
			map[string]any{"index": 2, "id": "call_big", "type": "function", "function": map[string]any{"name": "store", "arguments": bigArgs[100:]}},
		},
	}
	raw := sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": firstDelta, "finish_reason": nil}}})) +
		sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": secondDelta, "finish_reason": nil}}})) +
		sseEvent(mustJSON(t, map[string]any{"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "test-model", "choices": []any{map[string]any{"index": 0, "delta": thirdDelta, "finish_reason": "tool_calls"}}})) +
		"data: [DONE]\n\n"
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

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]json.RawMessage
		_ = json.NewDecoder(r.Body).Decode(&body)
		if string(body["stream"]) == "true" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, raw)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, baseline)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-tools", 0)

	streamRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-sse-tools"})
	if streamRec.Code != http.StatusOK || streamRec.Body.String() != raw {
		t.Fatalf("stream tool call response changed: %d", streamRec.Code)
	}
	baseRec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-base-tools"})
	if baseRec.Code != http.StatusOK {
		t.Fatalf("baseline non-stream request failed: %d %s", baseRec.Code, baseRec.Body.String())
	}
	streamRow := waitForUsageRow(t, env, "run-sse-tools", database.UsageStatusCompleted)
	baseRow := waitForUsageRow(t, env, "run-base-tools", database.UsageStatusCompleted)
	if streamRow.UsageSource != "estimated" || baseRow.UsageSource != "estimated" {
		t.Fatalf("both tool-call responses should be estimated: stream=%+v base=%+v", streamRow, baseRow)
	}
	if streamRow.OutputTokens <= 0 || streamRow.OutputTokens != baseRow.OutputTokens {
		t.Fatalf("fragmented tool-call structure was double counted: stream=%d base=%d",
			streamRow.OutputTokens, baseRow.OutputTokens)
	}
	if streamRow.ReasoningTokens != 0 || streamRow.CachedTokens != 0 {
		t.Fatalf("estimated usage must not claim reasoning/cached provider counts: %+v", streamRow)
	}
}

func TestSSEBufferLimitWithoutDroppingRawData(t *testing.T) {
	content := strings.Repeat("x", maxSSEEventProbeSize)
	chunk := mustJSON(t, map[string]any{
		"id": "big", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
		"choices": []any{map[string]any{"index": 0, "delta": map[string]any{"content": content}, "finish_reason": "stop"}},
	})
	const usageEvent = "data: {\"id\":\"s1\",\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n"
	t.Run("oversized event is discarded but later provider usage is trusted", func(t *testing.T) {
		raw := sseEvent(chunk) + usageEvent + "data: [DONE]\n\n"
		upstream := fragmentedServer(t, raw, 32<<10)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-limit-resync", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-limit-resync"})
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("oversized SSE event was dropped or altered: status=%d body_bytes=%d want=%d", rec.Code, rec.Body.Len(), len(raw))
		}
		row := waitForUsageRow(t, env, "run-sse-limit-resync", database.UsageStatusCompleted)
		if row.UsageSource != "provider" || row.InputTokens != 1 || row.OutputTokens != 1 || row.TotalTokens != 2 {
			t.Fatalf("later valid provider usage should survive an overflowed event: %+v", row)
		}
	})
	t.Run("oversized event without later provider usage stays unknown", func(t *testing.T) {
		raw := sseEvent(chunk) + "data: [DONE]\n\n"
		upstream := fragmentedServer(t, raw, 32<<10)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "sse-limit-no-usage", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-sse-limit-no-usage"})
		if rec.Code != http.StatusOK || rec.Body.String() != raw {
			t.Fatalf("oversized SSE event was dropped or altered: status=%d", rec.Code)
		}
		row := waitForUsageRow(t, env, "run-sse-limit-no-usage", database.UsageStatusUnknown)
		if row.InputTokens != 0 || row.OutputTokens != 0 {
			t.Fatalf("unestimated overflowed output must be unknown: %+v", row)
		}
	})
}

// maxSSEEventProbeSize is intentionally larger than the parser's 4 MiB event
// limit while still keeping the regression test quick.
const maxSSEEventProbeSize = 4<<20 + 1024
