// relay.go 按模型路由供应商，统一改写请求限制、处理 Usage、估算缺失用量并记录 Token 统计。
package handler

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/coustea/ModelGate/internal/token"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

type relayMeta struct {
	requestID string
	userID    string
	apiKeyID  int64
	model     string
	provider  string
	messages  []json.RawMessage
	tools     []json.RawMessage
	tokens    *token.Service
	usage     *service.UsageRecorder
	log       *zap.Logger
}

func (m *relayMeta) record(input, output, total int, source string) {
	if m.usage == nil {
		return
	}
	m.usage.Record(database.UsageRecord{
		RequestID:    m.requestID,
		UserID:       m.userID,
		APIKeyID:     m.apiKeyID,
		Model:        m.model,
		Provider:     m.provider,
		InputTokens:  input,
		OutputTokens: output,
		TotalTokens:  total,
		UsageSource:  source,
		CreatedAt:    time.Now().UTC(),
	})
}

func (m *relayMeta) inputTokens() (int, error) {
	result, err := m.tokens.Tokenize(token.TokenizeRequest{
		Model:    m.model,
		Messages: m.messages,
		Tools:    m.tools,
	})
	if err != nil {
		return 0, err
	}
	return result.InputTokens, nil
}

// ChatCompletions 解析请求模型并转发到模型配置的供应商，同时统计实际或估算 Usage。
func ChatCompletions(proxies map[string]http.Handler, tokens *token.Service, usage *service.UsageRecorder, baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		ctx := c.Request.Context()
		requestID := logger.RequestID(ctx)

		if encoding := strings.TrimSpace(c.GetHeader("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
			response.Error(c, http.StatusBadRequest, "unsupported content encoding")
			return
		}
		body, err := io.ReadAll(c.Request.Body)
		if err != nil {
			response.Error(c, http.StatusBadRequest, "invalid request body")
			return
		}
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(body, &fields); err != nil {
			response.Error(c, http.StatusBadRequest, "invalid request body")
			return
		}
		var model string
		if raw, ok := fields["model"]; !ok || json.Unmarshal(raw, &model) != nil || strings.TrimSpace(model) == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}
		model = strings.TrimSpace(model)
		spec, err := tokens.Spec(model)
		if err != nil {
			if errors.Is(err, token.ErrModelNotFound) {
				response.Error(c, http.StatusNotFound, "model not found")
				return
			}
			response.Error(c, http.StatusInternalServerError, "failed to resolve model spec")
			return
		}
		upstream, ok := proxies[spec.Provider]
		if !ok {
			log.Error("provider not configured for model",
				logger.RequestIDField(ctx),
				zap.String("model", model),
				zap.String("provider", spec.Provider),
			)
			response.Error(c, http.StatusInternalServerError, "provider not configured for model")
			return
		}
		middleware.SetProvider(c, spec.Provider)

		var requestStream bool
		if raw, ok := fields["stream"]; ok {
			_ = json.Unmarshal(raw, &requestStream)
		}
		meta := &relayMeta{
			requestID: requestID,
			model:     model,
			provider:  spec.Provider,
			tokens:    tokens,
			usage:     usage,
			log:       log,
		}
		if identity, ok := middleware.Identity(c); ok {
			meta.userID = identity.UserID
			meta.apiKeyID = identity.APIKeyID
		}
		if raw, ok := fields["messages"]; ok {
			_ = json.Unmarshal(raw, &meta.messages)
		}
		if raw, ok := fields["tools"]; ok {
			_ = json.Unmarshal(raw, &meta.tools)
		}

		modified := false
		hasTokenLimit := false
		for _, key := range []string{"max_tokens", "max_completion_tokens"} {
			if _, ok := fields[key]; ok {
				hasTokenLimit = true
				if capTokenField(fields, key, spec.MaxOutputTokens) {
					modified = true
				}
			}
		}
		if !hasTokenLimit {
			fields["max_tokens"] = json.RawMessage(strconv.Itoa(spec.MaxOutputTokens))
			modified = true
		}
		if requestStream && enableStreamUsage(fields) {
			modified = true
		}
		forwardBody := body
		if modified {
			forwardBody, err = json.Marshal(fields)
			if err != nil {
				response.Error(c, http.StatusInternalServerError, "failed to encode upstream request")
				return
			}
		}

		outReq := c.Request.Clone(ctx)
		outReq.Body = io.NopCloser(bytes.NewReader(forwardBody))
		outReq.ContentLength = int64(len(forwardBody))
		outReq.Header.Del("Content-Length")
		// 客户端选择供应商的旧请求头不再参与路由，避免透传到上游。
		outReq.Header.Del("X-Provider")

		log.Debug("relay request",
			logger.RequestIDField(ctx),
			zap.String("provider", spec.Provider),
			zap.String("model", model),
		)
		writer := newRelayWriter(c.Writer, meta, requestStream)
		defer writer.finish()
		upstream.ServeHTTP(writer, outReq)
	}
}

func capTokenField(fields map[string]json.RawMessage, key string, limit int) bool {
	raw := fields[key]
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return false
	}
	number, ok := value.(json.Number)
	if !ok {
		return false
	}
	current, err := number.Int64()
	if err != nil || current <= int64(limit) {
		return false
	}
	fields[key] = json.RawMessage(strconv.Itoa(limit))
	return true
}

func enableStreamUsage(fields map[string]json.RawMessage) bool {
	options := make(map[string]json.RawMessage)
	if raw, ok := fields["stream_options"]; ok {
		_ = json.Unmarshal(raw, &options)
	}
	if options == nil {
		options = make(map[string]json.RawMessage)
	}
	if string(bytes.TrimSpace(options["include_usage"])) == "true" {
		return false
	}
	options["include_usage"] = json.RawMessage("true")
	encoded, err := json.Marshal(options)
	if err != nil {
		return false
	}
	fields["stream_options"] = encoded
	return true
}

type relayMode int

const (
	modeUndecided relayMode = iota
	modeBuffer
	modePassthrough
	modeSSE
)

// relayWriter 在保留反向代理流式行为的同时拦截响应，以统一 Usage 并支持非流式改写。
type relayWriter struct {
	underlying    http.ResponseWriter
	meta          *relayMeta
	requestStream bool
	status        int
	wroteHeader   bool
	mode          relayMode
	buf           bytes.Buffer
	sse           *sseProcessor
}

func newRelayWriter(underlying http.ResponseWriter, meta *relayMeta, requestStream bool) *relayWriter {
	return &relayWriter{underlying: underlying, meta: meta, requestStream: requestStream}
}

func (w *relayWriter) Header() http.Header { return w.underlying.Header() }

func (w *relayWriter) Unwrap() http.ResponseWriter { return w.underlying }

func (w *relayWriter) WriteHeader(status int) {
	if w.wroteHeader {
		return
	}
	w.wroteHeader = true
	w.status = status
	contentType := strings.ToLower(w.Header().Get("Content-Type"))
	if status == http.StatusOK && w.requestStream && strings.HasPrefix(contentType, "text/event-stream") {
		w.mode = modeSSE
		w.sse = newSSEProcessor(w, w.meta)
		w.underlying.WriteHeader(status)
		return
	}
	if status >= 200 && status < 300 && strings.HasPrefix(contentType, "application/json") {
		w.mode = modeBuffer
		return
	}
	w.mode = modePassthrough
	w.underlying.WriteHeader(status)
}

func (w *relayWriter) Write(p []byte) (int, error) {
	if !w.wroteHeader {
		w.WriteHeader(http.StatusOK)
	}
	switch w.mode {
	case modeBuffer:
		return w.buf.Write(p)
	case modeSSE:
		return w.sse.Write(p)
	default:
		return w.underlying.Write(p)
	}
}

func (w *relayWriter) Flush() {
	if w.mode == modeBuffer || w.mode == modeUndecided {
		return
	}
	if flusher, ok := w.underlying.(http.Flusher); ok {
		flusher.Flush()
	}
}

func (w *relayWriter) finish() {
	if !w.wroteHeader {
		return
	}
	switch w.mode {
	case modeBuffer:
		w.finishBuffer()
	case modeSSE:
		w.sse.finish()
	}
}

func (w *relayWriter) finishBuffer() {
	body := w.buf.Bytes()
	if encoding := strings.TrimSpace(w.Header().Get("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
		w.writeBuffered(body)
		return
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(body, &fields); err != nil {
		w.writeBuffered(body)
		return
	}
	if processCompletionUsage(w.meta, fields) {
		if encoded, err := json.Marshal(fields); err == nil {
			body = encoded
		}
	}
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.writeBuffered(body)
}

func (w *relayWriter) writeBuffered(body []byte) {
	w.underlying.WriteHeader(w.status)
	_, _ = w.underlying.Write(body)
}

func processCompletionUsage(meta *relayMeta, fields map[string]json.RawMessage) bool {
	if raw, ok := fields["usage"]; ok && len(bytes.TrimSpace(raw)) > 0 && string(bytes.TrimSpace(raw)) != "null" {
		normalized, input, output, total, ok := normalizeUsage(raw)
		if ok {
			normalized["usage_source"] = "provider"
			encoded, err := json.Marshal(normalized)
			if err == nil {
				fields["usage"] = encoded
				meta.record(input, output, total, "provider")
				return true
			}
		}
	}
	input, err := meta.inputTokens()
	if err != nil {
		meta.log.Warn("estimate input tokens failed",
			zap.String("request_id", meta.requestID),
			zap.String("model", meta.model),
			zap.Error(err),
		)
		return false
	}
	output, err := estimateChoiceOutputTokens(meta, fields["choices"])
	if err != nil {
		meta.log.Warn("estimate output tokens failed",
			zap.String("request_id", meta.requestID),
			zap.String("model", meta.model),
			zap.Error(err),
		)
		return false
	}
	usage := map[string]any{
		"prompt_tokens":     input,
		"completion_tokens": output,
		"total_tokens":      input + output,
		"usage_source":      "estimated",
		"estimation_method": meta.tokens.EstimationMethod(meta.model),
	}
	encoded, err := json.Marshal(usage)
	if err != nil {
		return false
	}
	fields["usage"] = encoded
	meta.record(input, output, input+output, "estimated")
	return true
}

func estimateChoiceOutputTokens(meta *relayMeta, rawChoices json.RawMessage) (int, error) {
	if len(bytes.TrimSpace(rawChoices)) == 0 {
		return 0, nil
	}
	var choices []json.RawMessage
	if err := json.Unmarshal(rawChoices, &choices); err != nil {
		return 0, err
	}
	total := 0
	for _, rawChoice := range choices {
		var choice map[string]json.RawMessage
		if err := json.Unmarshal(rawChoice, &choice); err != nil {
			continue
		}
		content, reasoning, toolCalls := extractMessageOutput(choice["message"])
		tokens, err := meta.tokens.EstimateOutput(meta.model, content, reasoning, toolCalls)
		if err != nil {
			return 0, err
		}
		total += tokens
	}
	return total, nil
}

func extractMessageOutput(rawMessage json.RawMessage) (content, reasoning, toolCalls string) {
	if len(bytes.TrimSpace(rawMessage)) == 0 {
		return "", "", ""
	}
	var message map[string]json.RawMessage
	if err := json.Unmarshal(rawMessage, &message); err != nil {
		return "", "", ""
	}
	content = extractTextFromContent(message["content"])
	for _, key := range []string{"reasoning_content", "reasoning"} {
		if value := extractTextFromContent(message[key]); value != "" {
			reasoning += value
		}
	}
	if raw, ok := message["tool_calls"]; ok && len(bytes.TrimSpace(raw)) > 0 && string(bytes.TrimSpace(raw)) != "null" {
		if canonical, err := canonicalRawJSON(raw); err == nil {
			toolCalls = canonical
		} else {
			toolCalls = string(raw)
		}
	}
	return content, reasoning, toolCalls
}

func extractTextFromContent(raw json.RawMessage) string {
	if len(bytes.TrimSpace(raw)) == 0 || string(bytes.TrimSpace(raw)) == "null" {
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
		encoded, _ := json.Marshal(content)
		return string(encoded)
	}
}

func canonicalRawJSON(raw json.RawMessage) (string, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return "", err
	}
	encoded, err := json.Marshal(value)
	if err != nil {
		return "", err
	}
	return string(encoded), nil
}

func normalizeUsage(raw json.RawMessage) (map[string]any, int, int, int, bool) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value map[string]any
	if err := decoder.Decode(&value); err != nil {
		return nil, 0, 0, 0, false
	}
	input, hasInput := usageInt(value, "prompt_tokens", "input_tokens")
	output, hasOutput := usageInt(value, "completion_tokens", "output_tokens")
	if !hasInput && !hasOutput {
		return nil, 0, 0, 0, false
	}
	total := input + output
	value["prompt_tokens"] = input
	value["completion_tokens"] = output
	value["total_tokens"] = total
	return value, input, output, total, true
}

func usageInt(values map[string]any, keys ...string) (int, bool) {
	for _, key := range keys {
		raw, ok := values[key]
		if !ok {
			continue
		}
		switch number := raw.(type) {
		case json.Number:
			parsed, err := number.Int64()
			if err == nil && parsed >= 0 {
				return int(parsed), true
			}
		case float64:
			if number >= 0 && number == float64(int64(number)) {
				return int(number), true
			}
		}
	}
	return 0, false
}

type sseProcessor struct {
	writer       *relayWriter
	meta         *relayMeta
	pending      bytes.Buffer
	content      strings.Builder
	reasoning    strings.Builder
	toolCalls    strings.Builder
	streamID     string
	streamModel  string
	streamCreate int64
	recorded     bool
	finalized    bool
}

func newSSEProcessor(writer *relayWriter, meta *relayMeta) *sseProcessor {
	return &sseProcessor{writer: writer, meta: meta}
}

func (s *sseProcessor) Write(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	s.pending.Write(p)
	for {
		data := s.pending.Bytes()
		index := bytes.IndexByte(data, '\n')
		if index < 0 {
			break
		}
		line := append([]byte(nil), data[:index+1]...)
		s.pending.Next(index + 1)
		if err := s.processLine(string(line)); err != nil {
			return 0, err
		}
	}
	return len(p), nil
}

func (s *sseProcessor) processLine(line string) error {
	body := strings.TrimRight(line, "\r\n")
	ending := line[len(body):]
	if !strings.HasPrefix(body, "data:") {
		return s.writeRaw(line)
	}
	payload := strings.TrimSpace(body[len("data:"):])
	if payload == "[DONE]" {
		if !s.recorded {
			if err := s.injectEstimated(); err != nil {
				return err
			}
		}
		s.finalized = true
		return s.writeRaw(line)
	}
	if payload == "" || !strings.HasPrefix(payload, "{") {
		return s.writeRaw(line)
	}
	var chunk map[string]json.RawMessage
	if err := json.Unmarshal([]byte(payload), &chunk); err != nil {
		return s.writeRaw(line)
	}
	s.captureDelta(chunk)
	if rawUsage, ok := chunk["usage"]; ok && len(bytes.TrimSpace(rawUsage)) > 0 && string(bytes.TrimSpace(rawUsage)) != "null" {
		normalized, input, output, total, ok := normalizeUsage(rawUsage)
		if ok {
			normalized["usage_source"] = "provider"
			if usageBytes, err := json.Marshal(normalized); err == nil {
				chunk["usage"] = usageBytes
				if chunkBytes, err := json.Marshal(chunk); err == nil {
					s.recorded = true
					s.meta.record(input, output, total, "provider")
					line = "data: " + string(chunkBytes) + ending
				}
			}
		}
	}
	return s.writeRaw(line)
}

func (s *sseProcessor) captureDelta(chunk map[string]json.RawMessage) {
	if raw, ok := chunk["id"]; ok {
		var id string
		if json.Unmarshal(raw, &id) == nil && id != "" {
			s.streamID = id
		}
	}
	if raw, ok := chunk["model"]; ok {
		var model string
		if json.Unmarshal(raw, &model) == nil && model != "" {
			s.streamModel = model
		}
	}
	if raw, ok := chunk["created"]; ok {
		var created int64
		if json.Unmarshal(raw, &created) == nil && created > 0 {
			s.streamCreate = created
		}
	}
	rawChoices, ok := chunk["choices"]
	if !ok {
		return
	}
	var choices []json.RawMessage
	if err := json.Unmarshal(rawChoices, &choices); err != nil {
		return
	}
	for _, rawChoice := range choices {
		var choice map[string]json.RawMessage
		if err := json.Unmarshal(rawChoice, &choice); err != nil {
			continue
		}
		rawDelta, ok := choice["delta"]
		if !ok {
			continue
		}
		var delta map[string]json.RawMessage
		if err := json.Unmarshal(rawDelta, &delta); err != nil {
			continue
		}
		if text := extractTextFromContent(delta["content"]); text != "" {
			s.content.WriteString(text)
		}
		for _, key := range []string{"reasoning_content", "reasoning"} {
			if text := extractTextFromContent(delta[key]); text != "" {
				s.reasoning.WriteString(text)
			}
		}
		if rawCalls, ok := delta["tool_calls"]; ok && len(bytes.TrimSpace(rawCalls)) > 0 && string(bytes.TrimSpace(rawCalls)) != "null" {
			if canonical, err := canonicalRawJSON(rawCalls); err == nil {
				s.toolCalls.WriteString(canonical)
			} else {
				s.toolCalls.Write(rawCalls)
			}
		}
	}
}

func (s *sseProcessor) finish() {
	if s.finalized {
		return
	}
	if s.pending.Len() > 0 {
		_ = s.writeRaw(s.pending.String())
		s.pending.Reset()
	}
	if !s.recorded {
		_ = s.injectEstimated()
	}
	s.finalized = true
}

func (s *sseProcessor) injectEstimated() error {
	if s.recorded {
		return nil
	}
	input, err := s.meta.inputTokens()
	if err != nil {
		s.meta.log.Warn("estimate input tokens failed",
			zap.String("request_id", s.meta.requestID),
			zap.String("model", s.meta.model),
			zap.Error(err),
		)
		return nil
	}
	output, err := s.meta.tokens.EstimateOutput(
		s.meta.model,
		s.content.String(),
		s.reasoning.String(),
		s.toolCalls.String(),
	)
	if err != nil {
		s.meta.log.Warn("estimate output tokens failed",
			zap.String("request_id", s.meta.requestID),
			zap.String("model", s.meta.model),
			zap.Error(err),
		)
		return nil
	}
	usage := map[string]any{
		"prompt_tokens":     input,
		"completion_tokens": output,
		"total_tokens":      input + output,
		"usage_source":      "estimated",
		"estimation_method": s.meta.tokens.EstimationMethod(s.meta.model),
	}
	chunk := map[string]any{
		"id":      s.chunkID(),
		"object":  "chat.completion.chunk",
		"created": s.created(),
		"model":   s.modelName(),
		"choices": []any{},
		"usage":   usage,
	}
	encoded, err := json.Marshal(chunk)
	if err != nil {
		return nil
	}
	s.recorded = true
	s.meta.record(input, output, input+output, "estimated")
	return s.writeRaw("data: " + string(encoded) + "\n\n")
}

func (s *sseProcessor) chunkID() string {
	if s.streamID != "" {
		return s.streamID
	}
	return "chatcmpl-modelgate"
}

func (s *sseProcessor) created() int64 {
	if s.streamCreate > 0 {
		return s.streamCreate
	}
	return time.Now().Unix()
}

func (s *sseProcessor) modelName() string {
	if s.streamModel != "" {
		return s.streamModel
	}
	return s.meta.model
}

func (s *sseProcessor) writeRaw(text string) error {
	_, err := s.writer.underlying.Write([]byte(text))
	return err
}
