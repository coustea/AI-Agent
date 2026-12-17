// response.go observes one upstream model response and is the only implementation
// of SSE protocol parsing and response-side Usage accounting for Model Runtime.
//
// Two responsibilities are deliberately kept separate:
//   - raw response bytes are always forwarded to the client immediately;
//   - a side parser observes a copy for Usage and output estimation.
//
// SSE frames are never rewritten or injected. A call is completed only after a
// clean upstream EOF (or [DONE] plus clean EOF), never merely because a usage
// field appeared. Truncated, cancelled or oversized streams become unknown.
package model

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strconv"
	"strings"

	"github.com/coustea/ModelGate/internal/apierror"
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"go.uber.org/zap"
)

const (
	// One SSE line/event and the accumulated estimated output are both bounded.
	// Forwarding continues after a parse limit is hit; only reliability is lost.
	maxSSELineBytes     = 4 << 20
	maxSSEEventBytes    = 4 << 20
	maxOutputBytes      = 8 << 20
	maxReplayHeaderJSON = 4 << 10
)

// errOutputEstimateUnavailable marks output that cannot be estimated reliably
// because the stream exceeded the bounded parser budget or had invalid JSON.
var errOutputEstimateUnavailable = errors.New("output cannot be reliably estimated")

// callState is the Model Runtime view of one started Metering call. The Call
// handle owns idempotency/lease persistence; this struct only supplies request
// facts needed to estimate and assemble the final UsageResult.
type callState struct {
	ctx         context.Context
	requestCtx  context.Context
	call        *metering.Call
	spec        config.ModelSpec
	tokens      *metering.TokenEstimator
	usage       *metering.UsageRecorder
	inputTokens int
	model       string
	provider    string
	runID       string
	callID      string
	log         *zap.Logger
}

// logFields returns the structured fields shared by response-lifecycle logs.
func (s *callState) logFields(extra ...zap.Field) []zap.Field {
	fields := []zap.Field{
		logger.RequestIDField(s.ctx),
		zap.String("run_id", s.runID),
		zap.String("model", s.model),
		zap.String("provider", s.provider),
	}
	if s.callID != "" {
		fields = append(fields, zap.String("call_id", s.callID))
	}
	return append(fields, extra...)
}

// complete persists the normalized Usage result before the final response bytes
// may be written. A DB failure never loses the model response; the row stays
// pending and lease recovery converts it to unknown.
func (s *callState) complete(result metering.UsageResult, response *metering.CapturedResponse) {
	if err := s.usage.CompleteCall(s.ctx, s.call, metering.Completion{Usage: result, Response: response}); err != nil {
		s.log.Error("persist usage failed", s.logFields(zap.Error(err))...)
		// Best effort to leave explicit unknown state instead of a lease-less
		// pending row; if storage is still unavailable, recovery will do it.
		if unknownErr := s.usage.MarkUnknown(s.ctx, s.call); unknownErr != nil {
			s.log.Error("mark usage unknown after completion failure", s.logFields(zap.Error(unknownErr))...)
		}
	}
}

// unknown records the terminal unknown state. Unknown is never zero usage: the
// persisted token columns are cleared and Run aggregates report incomplete.
func (s *callState) unknown(reason string, cause error) {
	fields := s.logFields(zap.String("reason", reason))
	if cause != nil {
		fields = append(fields, zap.Error(cause))
	}
	s.log.Warn("usage unavailable, marking call unknown", fields...)
	if err := s.usage.MarkUnknown(s.ctx, s.call); err != nil {
		s.log.Error("persist unknown usage failed", s.logFields(zap.String("reason", reason), zap.Error(err))...)
	}
}

// responseMode decides how the upstream body is observed without changing the
// bytes sent to the client (except normal JSON Usage normalization).
type responseMode int

const (
	modeUndecided responseMode = iota
	modeBuffer
	modePassthrough
	modeSSE
)

// responseWriter sits between httputil.ReverseProxy and the real client writer.
// It forwards raw bytes and records the upstream read outcome so completion can
// depend on a genuinely finished transfer, not only on a seen usage field.
type responseWriter struct {
	underlying    http.ResponseWriter
	state         *callState
	requestStream bool
	status        int
	wroteHeader   bool
	mode          responseMode
	buf           bytes.Buffer
	sse           *sseParser

	readEOF  bool
	readErr  error
	writeErr error
	finished bool
}

// newResponseWriter creates the per-response observer; headers are still empty.
func newResponseWriter(underlying http.ResponseWriter, state *callState, requestStream bool) *responseWriter {
	return &responseWriter{underlying: underlying, state: state, requestStream: requestStream}
}

// Header exposes the upstream/transport header map used by ReverseProxy.
func (w *responseWriter) Header() http.Header { return w.underlying.Header() }

// Unwrap lets net/http response controllers see the real response writer.
func (w *responseWriter) Unwrap() http.ResponseWriter { return w.underlying }

// WriteHeader selects the observation mode from the actual upstream status and
// content type. Non-2xx and non-JSON bodies are passed through untouched.
func (w *responseWriter) WriteHeader(status int) {
	if w.wroteHeader {
		return
	}
	// ReverseProxy may forward informational 1xx responses first; they are not
	// the final status and must not select a response observation mode.
	if status >= 100 && status < 200 {
		w.underlying.WriteHeader(status)
		return
	}
	w.wroteHeader = true
	w.status = status
	contentType := strings.ToLower(w.Header().Get("Content-Type"))
	switch {
	case status == http.StatusOK && w.requestStream && strings.HasPrefix(contentType, "text/event-stream"):
		w.mode = modeSSE
		w.sse = newSSEParser(w.state)
		w.underlying.WriteHeader(status)
	case status >= 200 && status < 300 && strings.HasPrefix(contentType, "application/json"):
		w.mode = modeBuffer
	default:
		w.mode = modePassthrough
		w.underlying.WriteHeader(status)
	}
}

// Write first forwards bytes to the client in streaming modes and only then
// feeds the same bytes to a bounded parser. Parser failures never interrupt
// forwarding; they only affect whether Usage can be confirmed later.
func (w *responseWriter) Write(p []byte) (int, error) {
	if !w.wroteHeader {
		w.WriteHeader(http.StatusOK)
	}
	switch w.mode {
	case modeBuffer:
		return w.buf.Write(p)
	case modeSSE:
		n, err := w.underlying.Write(p)
		if n > 0 {
			w.sse.consume(p[:n])
		}
		if err != nil {
			w.writeErr = err
			return n, err
		}
		if n != len(p) {
			w.writeErr = io.ErrShortWrite
			return n, io.ErrShortWrite
		}
		return n, nil
	default:
		n, err := w.underlying.Write(p)
		if err != nil {
			w.writeErr = err
		}
		return n, err
	}
}

// Flush forwards immediate flushes in SSE/passthrough mode; buffered JSON is
// written only after its final Usage has been decided.
func (w *responseWriter) Flush() {
	if w.mode == modeBuffer || w.mode == modeUndecided {
		return
	}
	if flusher, ok := w.underlying.(http.Flusher); ok {
		flusher.Flush()
	}
}

// ObserveBody wraps the upstream response body to record whether the transport
// Read reached a clean EOF or ended with an error. This is how mid-stream
// disconnects are distinguished from a genuinely complete model stream.
func (w *responseWriter) ObserveBody(body io.ReadCloser) io.ReadCloser {
	return &observedBody{ReadCloser: body, writer: w}
}

// observedBody records only read termination; it adds no buffering of its own.
type observedBody struct {
	io.ReadCloser
	writer *responseWriter
}

// Read records the first transport termination without changing returned data.
func (b *observedBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if err != nil {
		if errors.Is(err, io.EOF) {
			b.writer.readEOF = true
		} else {
			b.writer.readErr = err
		}
	}
	return n, err
}

// finish is the single terminal hook for every response path. It never leaves
// an active Pending call without either a completed or unknown transition.
func (w *responseWriter) finish() {
	if w.finished {
		return
	}
	w.finished = true
	if !w.wroteHeader {
		w.state.unknown("upstream returned no response", nil)
		return
	}
	switch w.mode {
	case modeBuffer:
		w.finishBuffer()
	case modeSSE:
		w.finishSSE()
	default:
		w.state.unknown("upstream response has no parseable usage", nil)
	}
}

// finishBuffer handles a successful non-stream JSON response. It normalizes or
// estimates Usage, persists the completed row first, then writes the final body.
func (w *responseWriter) finishBuffer() {
	body := w.buf.Bytes()
	// A read error, client cancellation or a short downstream write means the
	// upstream/model call did not finish cleanly; no partial output is billed as
	// complete. For a transport failure before any bytes were sent, return 502.
	if w.readErr != nil || !w.readEOF || w.writeErr != nil || w.state.ctx.Err() != nil {
		cause := w.readErr
		if cause == nil {
			cause = w.state.ctx.Err()
		}
		w.state.unknown("upstream response interrupted", cause)
		if w.state.requestCtx.Err() == nil && w.state.ctx.Err() == nil && w.writeErr == nil {
			w.writeJSONError(http.StatusBadGateway, "upstream response interrupted")
		}
		return
	}
	if encoding := strings.TrimSpace(w.Header().Get("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
		w.state.unknown("compressed response cannot be parsed", nil)
		w.writeFinalBody(body)
		return
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(body, &fields); err != nil || fields == nil {
		w.state.unknown("invalid JSON response", err)
		w.writeFinalBody(body)
		return
	}
	result, ok := processCompletionUsage(w.state, fields)
	if ok {
		if encoded, err := json.Marshal(fields); err == nil {
			body = encoded
		} else {
			ok = false
		}
	}
	if !ok {
		w.state.unknown("usage unavailable", nil)
		w.writeFinalBody(body)
		return
	}
	captured := &metering.CapturedResponse{
		Status:      w.status,
		ContentType: w.Header().Get("Content-Type"),
		Headers:     captureReplayHeaders(w.Header()),
		Body:        body,
	}
	// Persist before writing so a caller querying immediately after the HTTP
	// response cannot observe a still-pending row for a finished model call.
	w.state.complete(result, captured)
	w.writeFinalBody(body)
}

// finishSSE decides stream completion only after the upstream read ended.
// Provider Usage wins; estimated output is allowed only for a clean, complete
// stream with a trustworthy parser. Everything else is explicitly unknown.
func (w *responseWriter) finishSSE() {
	w.sse.end()
	normal := w.readErr == nil && w.readEOF && w.writeErr == nil && w.state.ctx.Err() == nil && !w.sse.terminalInvalid()
	if !normal {
		cause := w.readErr
		if cause == nil {
			cause = w.state.ctx.Err()
		}
		if cause == nil {
			reason := "stream interrupted or incomplete"
			if w.sse.eventOverflow {
				reason = "SSE parser buffer limit exceeded"
			} else if w.sse.terminalInvalid() {
				reason = "stream ended with invalid or incomplete event data"
			}
			w.state.unknown(reason, nil)
		} else {
			w.state.unknown("stream interrupted", cause)
		}
		return
	}
	if w.sse.providerUsage != nil {
		w.state.complete(*w.sse.providerUsage, nil)
		return
	}
	if w.sse.estimationUnreliable || w.sse.invalidEvents || w.sse.output.overflow {
		w.state.unknown("stream output cannot be reliably estimated", nil)
		return
	}
	output, err := w.sse.output.estimate(w.state)
	if err != nil {
		w.state.unknown("estimate output usage failed", err)
		return
	}
	_, result := metering.EstimatedUsageFields(int64(w.state.inputTokens), int64(output), w.state.tokens.EstimationMethod(w.state.spec))
	w.state.complete(result, nil)
}

// writeFinalBody commits a buffered upstream response with its status and a
// recomputed Content-Length after optional JSON Usage normalization.
func (w *responseWriter) writeFinalBody(body []byte) {
	if w.state.requestCtx.Err() != nil || w.writeErr != nil {
		return
	}
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.underlying.WriteHeader(w.status)
	n, err := w.underlying.Write(body)
	if err != nil {
		w.writeErr = err
	} else if n != len(body) {
		w.writeErr = io.ErrShortWrite
	}
}

// writeJSONError is used only before any buffered response bytes were written;
// it preserves the OpenAI error contract for an interrupted non-stream upstream.
func (w *responseWriter) writeJSONError(status int, message string) {
	body, err := json.Marshal(apierror.OpenAIErrorBody(status, message))
	if err != nil {
		return
	}
	w.Header().Del("Content-Encoding")
	w.Header().Del("Content-Length")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.underlying.WriteHeader(status)
	_, _ = w.underlying.Write(body)
}

// processCompletionUsage normalizes provider Usage when valid and otherwise
// estimates input (from the single preflight result) plus all choice outputs.
func processCompletionUsage(state *callState, fields map[string]json.RawMessage) (metering.UsageResult, bool) {
	if raw, ok := fields["usage"]; ok && !isJSONNull(raw) {
		if normalized, values, ok := metering.NormalizeProviderUsage(raw); ok {
			if encoded, err := json.Marshal(normalized); err == nil {
				fields["usage"] = encoded
				return metering.ProviderUsageResult(values), true
			}
		}
		// Malformed or partial provider usage falls back to estimation rather
		// than being presented as provider truth.
	}
	output, err := estimateCompletionOutput(state, fields["choices"])
	if err != nil {
		return metering.UsageResult{}, false
	}
	usage, result := metering.EstimatedUsageFields(
		int64(state.inputTokens), int64(output), state.tokens.EstimationMethod(state.spec),
	)
	encoded, err := json.Marshal(usage)
	if err != nil {
		return metering.UsageResult{}, false
	}
	fields["usage"] = encoded
	return result, true
}

// estimateCompletionOutput sums per-choice output tokens from a non-stream
// message. It uses the same bounded output accumulator as the SSE observer.
func estimateCompletionOutput(state *callState, rawChoices json.RawMessage) (int, error) {
	if len(bytes.TrimSpace(rawChoices)) == 0 || isJSONNull(rawChoices) {
		return 0, nil
	}
	acc := newOutputAccumulator()
	if err := acc.addChoices(rawChoices, false); err != nil {
		return 0, err
	}
	return acc.estimate(state)
}

// extractTextFromContent extracts text from a string or block-array content.
// Non-text blocks contribute no text token; their structural budget is counted
// by the request estimator (images have a fixed estimate in MediaInfo).
func extractTextFromContent(raw json.RawMessage) string {
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return ""
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return ""
	}
	switch content := value.(type) {
	case string:
		return content
	case []any:
		var builder strings.Builder
		for _, item := range content {
			switch block := item.(type) {
			case string:
				builder.WriteString(block)
			case map[string]any:
				if text, ok := block["text"].(string); ok {
					builder.WriteString(text)
				}
			}
		}
		return builder.String()
	default:
		return ""
	}
}

// reasoningFromFields returns one reasoning channel only. Providers often send
// mirrored reasoning_content/reasoning values; summing both would double-bill.
func reasoningFromFields(fields map[string]json.RawMessage) string {
	if value := extractTextFromContent(fields["reasoning_content"]); value != "" {
		return value
	}
	return extractTextFromContent(fields["reasoning"])
}

// outputAccumulator bounds estimated output and merges streamed tool call
// fragments by index. Only final canonical tool-call JSON is counted once.
type outputAccumulator struct {
	choices  map[int]*choiceOutput
	order    []int
	used     int
	limit    int
	overflow bool
}

// choiceOutput holds one choice's accumulated text and indexed tool calls.
type choiceOutput struct {
	content   strings.Builder
	reasoning strings.Builder
	tools     map[int]*toolCallOutput
	toolOrder []int
}

// toolCallOutput holds canonical fields merged across streaming deltas.
type toolCallOutput struct {
	id        string
	kind      string
	name      string
	arguments strings.Builder
}

// newOutputAccumulator creates a bounded accumulator for one response.
func newOutputAccumulator() *outputAccumulator {
	return &outputAccumulator{choices: make(map[int]*choiceOutput), limit: maxOutputBytes}
}

// choice returns the accumulator for a choice index, creating it in first-seen order.
func (a *outputAccumulator) choice(index int) *choiceOutput {
	c, ok := a.choices[index]
	if !ok {
		c = &choiceOutput{tools: make(map[int]*toolCallOutput)}
		a.choices[index] = c
		a.order = append(a.order, index)
	}
	return c
}

// appendText adds text only while the global output budget allows it. Once
// overflow occurs, forwarding continues but estimation is marked unreliable.
func (a *outputAccumulator) appendText(dst *strings.Builder, text string) {
	if text == "" || a.overflow {
		return
	}
	if a.used+len(text) > a.limit {
		a.overflow = true
		return
	}
	dst.WriteString(text)
	a.used += len(text)
}

// addChoices consumes an SSE choices array (streaming) or a message choices
// array (non-stream) and merges content, reasoning and tool call deltas.
func (a *outputAccumulator) addChoices(raw json.RawMessage, streaming bool) error {
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return nil
	}
	var choices []json.RawMessage
	if err := json.Unmarshal(raw, &choices); err != nil {
		return fmt.Errorf("choices must be an array")
	}
	for position, rawChoice := range choices {
		var choice map[string]json.RawMessage
		if err := json.Unmarshal(rawChoice, &choice); err != nil || choice == nil {
			return fmt.Errorf("choice must be an object")
		}
		index := position
		if rawIndex, ok := choice["index"]; ok && !isJSONNull(rawIndex) {
			var parsed int
			if err := json.Unmarshal(rawIndex, &parsed); err != nil || parsed < 0 {
				return fmt.Errorf("choice index must be a non-negative integer")
			}
			index = parsed
		}
		field := "delta"
		if !streaming {
			field = "message"
		}
		rawFields, ok := choice[field]
		if !ok || isJSONNull(rawFields) {
			continue
		}
		var parts map[string]json.RawMessage
		if err := json.Unmarshal(rawFields, &parts); err != nil || parts == nil {
			return fmt.Errorf("choice %s must be an object", field)
		}
		c := a.choice(index)
		a.appendText(&c.content, extractTextFromContent(parts["content"]))
		a.appendText(&c.reasoning, reasoningFromFields(parts))
		if rawCalls, ok := parts["tool_calls"]; ok && !isJSONNull(rawCalls) {
			if err := a.addToolCalls(c, rawCalls, streaming); err != nil {
				return err
			}
		}
	}
	return nil
}

// addToolCalls merges tool_call deltas by index. Streaming deltas often repeat
// only index/arguments; id/type/name are kept once, arguments are concatenated.
func (a *outputAccumulator) addToolCalls(out *choiceOutput, raw json.RawMessage, streaming bool) error {
	var calls []json.RawMessage
	if err := json.Unmarshal(raw, &calls); err != nil {
		return fmt.Errorf("tool_calls must be an array")
	}
	for position, rawCall := range calls {
		var call map[string]json.RawMessage
		if err := json.Unmarshal(rawCall, &call); err != nil || call == nil {
			return fmt.Errorf("tool_calls entries must be objects")
		}
		index := position
		if rawIndex, ok := call["index"]; ok && !isJSONNull(rawIndex) {
			var parsed int
			if err := json.Unmarshal(rawIndex, &parsed); err != nil || parsed < 0 {
				return fmt.Errorf("tool_calls index must be a non-negative integer")
			}
			index = parsed
		} else if !streaming {
			index = position
		}
		merged, ok := out.tools[index]
		if !ok {
			merged = &toolCallOutput{}
			out.tools[index] = merged
			out.toolOrder = append(out.toolOrder, index)
		}
		if id, ok := jsonStringValue(call["id"]); ok && id != "" && merged.id == "" {
			merged.id = id
		}
		if kind, ok := jsonStringValue(call["type"]); ok && kind != "" && merged.kind == "" {
			merged.kind = kind
		}
		if rawFunction, exists := call["function"]; exists && !isJSONNull(rawFunction) {
			var function map[string]json.RawMessage
			if err := json.Unmarshal(rawFunction, &function); err != nil || function == nil {
				return fmt.Errorf("tool_call function must be an object")
			}
			if name, ok := jsonStringValue(function["name"]); ok && name != "" && merged.name == "" {
				merged.name = name
			}
			if rawArguments, exists := function["arguments"]; exists && !isJSONNull(rawArguments) {
				var arguments string
				if err := json.Unmarshal(rawArguments, &arguments); err != nil {
					// A few compatible servers send an object instead of a JSON
					// string. Treat its compact JSON as the argument fragment.
					arguments = compactJSONString(rawArguments)
				}
				a.appendText(&merged.arguments, arguments)
			}
		}
	}
	return nil
}

// compactJSONString returns compact JSON for a value already known to be valid.
func compactJSONString(raw json.RawMessage) string {
	var compacted bytes.Buffer
	if err := json.Compact(&compacted, raw); err != nil {
		return ""
	}
	return compacted.String()
}

// canonicalToolCallsJSON builds the final tool_calls array without streaming
// structural duplication: index and repeated id/type/name are not emitted per
// delta. Arguments are escaped as a JSON string exactly once.
func (a *outputAccumulator) canonicalToolCallsJSON(c *choiceOutput) (string, error) {
	if len(c.toolOrder) == 0 {
		return "", nil
	}
	indices := append([]int(nil), c.toolOrder...)
	sort.Ints(indices)
	type canonicalFunction struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	}
	type canonicalCall struct {
		ID       string            `json:"id,omitempty"`
		Type     string            `json:"type,omitempty"`
		Function canonicalFunction `json:"function"`
	}
	calls := make([]canonicalCall, 0, len(indices))
	for _, index := range indices {
		merged := c.tools[index]
		calls = append(calls, canonicalCall{
			ID:   merged.id,
			Type: merged.kind,
			Function: canonicalFunction{
				Name:      merged.name,
				Arguments: merged.arguments.String(),
			},
		})
	}
	encoded, err := json.Marshal(calls)
	if err != nil {
		return "", err
	}
	return string(encoded), nil
}

// estimate converts the accumulated content into output Token counts using the
// shared TokenEstimator. One message overhead is charged per choice.
func (a *outputAccumulator) estimate(state *callState) (int, error) {
	if a.overflow {
		return 0, errOutputEstimateUnavailable
	}
	indices := append([]int(nil), a.order...)
	sort.Ints(indices)
	total := 0
	for _, index := range indices {
		c := a.choices[index]
		toolCalls, err := a.canonicalToolCallsJSON(c)
		if err != nil {
			return 0, err
		}
		tokens, err := state.tokens.EstimateOutput(state.spec, c.content.String(), c.reasoning.String(), toolCalls)
		if err != nil {
			return 0, err
		}
		total += tokens
	}
	return total, nil
}

// sseParser is a bounded incremental SSE event parser. It consumes the same
// bytes that were already forwarded to the client; it never writes or delays.
type sseParser struct {
	state *callState

	line []byte
	data []byte

	hasData  bool
	skipLF   bool
	skipLine bool
	done     bool

	// eventOverflow means the current event exceeded a memory bound and is
	// discarded until its blank-line terminator; parsing then resumes. The
	// overall output estimate remains unreliable, but a later valid provider
	// usage event is still trustworthy.
	eventOverflow        bool
	estimationUnreliable bool

	validEvents      int
	invalidEvents    bool
	lastEventInvalid bool
	providerUsage    *metering.UsageResult
	output           *outputAccumulator
}

// newSSEParser creates a parser only for an actual SSE response.
func newSSEParser(state *callState) *sseParser {
	return &sseParser{state: state, output: newOutputAccumulator()}
}

// consume advances the SSE state machine over a forwarded byte chunk. LF, CRLF
// and CR line endings are handled; events may span any number of chunks.
func (p *sseParser) consume(chunk []byte) {
	if p.done {
		return
	}
	for _, b := range chunk {
		if p.done {
			return
		}
		if p.skipLF {
			p.skipLF = false
			if b == '\n' {
				continue
			}
		}
		if b == '\n' || b == '\r' {
			if b == '\r' {
				p.skipLF = true
			}
			if p.skipLine {
				// Finish discarding an oversized line; the event stays marked
				// overflow until its empty-line separator arrives.
				p.skipLine = false
				continue
			}
			p.finishLine()
			continue
		}
		if p.skipLine {
			continue
		}
		if len(p.line) >= maxSSELineBytes {
			// Drop the oversized line and skip to the next delimiter. Raw
			// forwarding already happened before parser consumption.
			p.line = p.line[:0]
			p.overflowEvent()
			p.skipLine = true
			continue
		}
		p.line = append(p.line, b)
	}
}

// finishLine dispatches an empty line as the SSE event separator and otherwise
// stores only the fields needed for Usage ("data"). Unknown fields are ignored.
func (p *sseParser) finishLine() {
	line := string(p.line)
	p.line = p.line[:0]
	if line == "" {
		if p.eventOverflow {
			// The blank line terminates the unreliable event; resume parsing
			// at the next event instead of disabling the whole stream.
			p.eventOverflow = false
			p.data = p.data[:0]
			p.hasData = false
			return
		}
		p.dispatch()
		return
	}
	if p.eventOverflow {
		return
	}
	if strings.HasPrefix(line, ":") {
		return
	}
	field, value, hasColon := strings.Cut(line, ":")
	if !hasColon {
		value = ""
	}
	if !strings.HasPrefix(value, " ") {
		// SSE permits an optional single space after the colon only.
	} else {
		value = value[1:]
	}
	if field != "data" {
		return
	}
	if p.hasData {
		if len(p.data)+1+len(value) > maxSSEEventBytes {
			p.overflowEvent()
			return
		}
		p.data = append(p.data, '\n')
	} else if len(value) > maxSSEEventBytes {
		p.overflowEvent()
		return
	}
	p.data = append(p.data, value...)
	p.hasData = true
}

// dispatch processes one complete SSE event payload. A payload that is not a
// JSON object is recorded as an invalid event but never interrupts forwarding.
func (p *sseParser) dispatch() {
	if !p.hasData {
		return
	}
	payload := string(p.data)
	p.data = p.data[:0]
	p.hasData = false
	trimmed := strings.TrimSpace(payload)
	if trimmed == "" {
		p.lastEventInvalid = false
		return
	}
	if trimmed == "[DONE]" {
		p.done = true
		p.lastEventInvalid = false
		return
	}
	var chunk map[string]json.RawMessage
	if err := json.Unmarshal([]byte(trimmed), &chunk); err != nil || chunk == nil {
		p.invalidEvents = true
		p.lastEventInvalid = true
		return
	}
	p.validEvents++
	p.lastEventInvalid = false
	if rawUsage, ok := chunk["usage"]; ok && !isJSONNull(rawUsage) {
		if _, values, ok := metering.NormalizeProviderUsage(rawUsage); ok {
			result := metering.ProviderUsageResult(values)
			p.providerUsage = &result
		} else {
			// Malformed provider usage must not be trusted; if the stream ends
			// normally without another valid usage chunk, estimation is used.
			p.providerUsage = nil
		}
	}
	if rawChoices, ok := chunk["choices"]; ok && !isJSONNull(rawChoices) {
		if err := p.output.addChoices(rawChoices, true); err != nil {
			p.invalidEvents = true
			p.lastEventInvalid = true
			return
		}
	}
}

// overflowEvent marks the current event unreliable and discards its partial
// data. The blank-line separator will clear eventOverflow and let later events
// (notably a final provider-usage chunk) be parsed normally.
func (p *sseParser) overflowEvent() {
	p.estimationUnreliable = true
	p.eventOverflow = true
	p.data = p.data[:0]
	p.hasData = false
}

// end flushes the final unterminated SSE line/event at EOF. A complete JSON
// payload in the final line is processed; a partial JSON payload is recorded as
// a protocol error and makes the final call unknown.
func (p *sseParser) end() {
	if p.done {
		return
	}
	if p.skipLine {
		// The stream ended in the middle of an oversized line/event. No blank
		// separator confirmed the event boundary, so it is an invalid tail.
		p.lastEventInvalid = true
		p.eventOverflow = true
		return
	}
	// The last network line may not have a trailing newline. It is still a line
	// according to the EOF requirement; process it before dispatching pending data.
	if len(p.line) > 0 {
		p.finishLine()
	}
	if p.hasData && !p.eventOverflow {
		p.dispatch()
	}
	if p.eventOverflow {
		// EOF without the event separator leaves an unconfirmed oversized event.
		p.lastEventInvalid = true
	}
}

// terminalInvalid reports whether the stream ended in a state that cannot be
// trusted as a normal completion, regardless of earlier usage chunks.
func (p *sseParser) terminalInvalid() bool {
	return p.lastEventInvalid || p.validEvents == 0
}

// captureReplayHeaders snapshots only safe, meaningful response headers for an
// idempotent replay. Request IDs, CORS, dates and hop-by-hop headers are not
// persisted; gateway middleware regenerates its own per-request headers.
func captureReplayHeaders(header http.Header) map[string]string {
	out := make(map[string]string)
	for _, name := range []string{"Content-Type", "Cache-Control", "Content-Disposition", "ETag", "Last-Modified"} {
		if values := header.Values(name); len(values) > 0 {
			value := strings.Join(values, ", ")
			if len(value) <= maxReplayHeaderJSON {
				out[name] = value
			}
		}
	}
	return out
}

// isJSONNull reports whether a raw JSON value is the literal null.
func isJSONNull(raw json.RawMessage) bool {
	return string(bytes.TrimSpace(raw)) == "null"
}

// jsonStringValue reads a JSON string and reports whether the value was a string.
func jsonStringValue(raw json.RawMessage) (string, bool) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return "", false
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return "", false
	}
	return value, true
}
