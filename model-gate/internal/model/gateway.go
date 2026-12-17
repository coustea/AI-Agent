// gateway.go is the Model Runtime entry point for Chat Completions and token
// estimation. It resolves the model, enforces budgets and model capabilities,
// adapts request parameters, then delegates the whole call lifecycle to Metering.
// It never creates UsageRecord values, fingerprints requests or runs DB queries.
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

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
)

// Error is a Model Runtime business error with an HTTP status. HTTP handlers
// translate this value into the required OpenAI or gateway response envelope.
type Error struct {
	Status  int
	Message string
}

// Error returns the user-safe message; internal causes are logged separately.
func (e *Error) Error() string { return e.Message }

// Gateway composes the model catalog, token estimator, metering recorder and
// provider transports. It is the only business entry for model requests.
type Gateway struct {
	catalog *Catalog
	tokens  *metering.TokenEstimator
	usage   *metering.UsageRecorder
	proxies map[string]http.Handler
	log     *zap.Logger
}

// ChatRequest is the HTTP-layer input after JSON and header validation.
type ChatRequest struct {
	Request   *http.Request
	Body      []byte
	Fields    map[string]json.RawMessage
	Model     string
	Stream    bool
	UserID    string
	APIKeyID  int64
	RunID     string
	CallID    string
	RequestID string
}

// NewGateway wires model business dependencies; nil logs become a no-op logger.
func NewGateway(catalog *Catalog, tokens *metering.TokenEstimator, usage *metering.UsageRecorder, proxies map[string]http.Handler, baseLog *zap.Logger) *Gateway {
	if baseLog == nil {
		baseLog = zap.NewNop()
	}
	return &Gateway{catalog: catalog, tokens: tokens, usage: usage, proxies: proxies, log: baseLog}
}

// Tokenize resolves the public model name and estimates the complete request
// context, including schemas and unknown extra fields, using the same estimator
// as the Chat preflight.
func (g *Gateway) Tokenize(modelName string, fields map[string]json.RawMessage) (metering.TokenizeResult, error) {
	target, err := g.catalog.Resolve(modelName)
	if err != nil {
		return metering.TokenizeResult{}, err
	}
	result, err := g.tokens.Tokenize(target.Spec, fields)
	if err != nil {
		return metering.TokenizeResult{}, err
	}
	result.Model = target.Name
	return result, nil
}

// ResolveModel returns a model target and its input budget for /v1/models/spec.
func (g *Gateway) ResolveModel(modelName string) (Target, int, error) {
	target, err := g.catalog.Resolve(modelName)
	if err != nil {
		return Target{}, 0, err
	}
	budget, err := g.tokens.InputBudget(target.Spec)
	if err != nil {
		return Target{}, 0, err
	}
	return target, budget, nil
}

// ListModels 返回当前进程可实际使用的模型（已通过 Tokenizer 与预算校验），
// 按 Provider、模型名稳定排序。请求选择模型前由前端读取该目录；列表不包含
// Provider 连接配置，也不会调用上游或消耗模型限流额度。
func (g *Gateway) ListModels() []ModelInfo {
	models := make([]ModelInfo, 0, len(g.catalog.models))
	for name, spec := range g.catalog.models {
		if err := g.tokens.ValidateModel(spec); err != nil {
			g.log.Warn("skip unavailable model from model list",
				zap.String("model", name), zap.Error(err))
			continue
		}
		budget, _ := g.tokens.InputBudget(spec)
		models = append(models, ModelInfo{
			Model:            name,
			Provider:         spec.Provider,
			ContextWindow:    spec.ContextWindow,
			MaxOutputTokens:  spec.MaxOutputTokens,
			InputBudget:      budget,
			SupportsVision:   spec.SupportsVision,
			SupportsTools:    spec.SupportsTools,
			SupportsThinking: spec.Thinking.Supported,
		})
	}
	sort.Slice(models, func(i, j int) bool {
		if models[i].Provider != models[j].Provider {
			return models[i].Provider < models[j].Provider
		}
		return models[i].Model < models[j].Model
	})
	return models
}

// Chat executes one model call. Validation and budget checks happen before
// Metering registers a pending row; the upstream call is made only through the
// provider transport and only after idempotency state is confirmed.
// The returned provider is used by the HTTP access log.
func (g *Gateway) Chat(ctx context.Context, req ChatRequest, writer http.ResponseWriter) (string, error) {
	target, err := g.catalog.Resolve(req.Model)
	if err != nil {
		return "", mapCatalogError(err)
	}
	provider := target.ProviderName
	upstream := g.proxies[provider]
	if upstream == nil {
		return provider, &Error{Status: http.StatusInternalServerError, Message: "provider transport not configured"}
	}
	if req.Request == nil {
		return provider, &Error{Status: http.StatusInternalServerError, Message: "request context is missing"}
	}
	if g.usage == nil {
		return provider, &Error{Status: http.StatusInternalServerError, Message: "usage recorder not configured"}
	}
	if req.UserID == "" || req.APIKeyID <= 0 {
		return provider, &Error{Status: http.StatusInternalServerError, Message: "request identity is missing"}
	}

	// Tokenize validates message/tool structure and model capabilities together
	// with the budget. This single pass also supplies the input count used later
	// for estimated Usage, so the request is never parsed or estimated twice.
	input, err := g.tokens.Tokenize(target.Spec, req.Fields)
	if err != nil {
		return provider, mapTokenizeError(err)
	}
	if input.InputTokens > input.InputBudget {
		return provider, &Error{
			Status:  http.StatusBadRequest,
			Message: fmt.Sprintf("input tokens %d exceed input budget %d", input.InputTokens, input.InputBudget),
		}
	}

	// Adaptation is the only place that rewrites model-specific parameters.
	if err := AdaptRequest(req.Fields, target.Spec, req.Stream); err != nil {
		if errors.Is(err, errUnsupportedProfile) {
			return provider, &Error{Status: http.StatusInternalServerError, Message: err.Error()}
		}
		return provider, &Error{Status: http.StatusBadRequest, Message: err.Error()}
	}
	req.Fields["model"] = mustJSONString(target.UpstreamModel)
	forwardBody, err := json.Marshal(req.Fields)
	if err != nil {
		return provider, &Error{Status: http.StatusInternalServerError, Message: "failed to encode upstream request"}
	}

	// Metering owns fingerprinting, Pending insert, conflict lookup, replay and
	// every idempotency decision. Any non-conflict error is uncertain state and
	// must stop before the upstream call (the handler maps it to 503).
	begin, err := g.usage.BeginCall(ctx, metering.CallRequest{
		RunID:     req.RunID,
		CallID:    req.CallID,
		RequestID: req.RequestID,
		UserID:    req.UserID,
		APIKeyID:  req.APIKeyID,
		Model:     target.Name,
		Provider:  provider,
		Streaming: req.Stream,
		Body:      req.Body,
	})
	if err != nil {
		var conflict *metering.CallConflict
		if errors.As(err, &conflict) {
			return provider, &Error{Status: http.StatusConflict, Message: conflict.Message}
		}
		if errors.Is(err, metering.ErrInvalidRequest) {
			return provider, &Error{Status: http.StatusBadRequest, Message: "invalid request body"}
		}
		g.log.Error("register pending usage failed",
			logger.RequestIDField(ctx),
			zap.String("call_id", req.CallID),
			zap.String("run_id", req.RunID),
			zap.Error(err),
		)
		return provider, &Error{Status: http.StatusServiceUnavailable, Message: "usage state unavailable"}
	}
	if begin.Replay != nil {
		if err := writeReplay(writer, begin.Replay); err != nil {
			g.log.Error("write replayed response failed",
				logger.RequestIDField(ctx), zap.String("call_id", req.CallID), zap.Error(err))
		}
		return provider, nil
	}

	state := &callState{
		ctx:         begin.Call.Context(),
		requestCtx:  req.Request.Context(),
		call:        begin.Call,
		spec:        target.Spec,
		tokens:      g.tokens,
		usage:       g.usage,
		inputTokens: input.InputTokens,
		model:       target.Name,
		provider:    provider,
		runID:       req.RunID,
		callID:      req.CallID,
		log:         g.log,
	}
	response := newResponseWriter(writer, state, req.Stream)
	// Every path after BeginCall must finish the record; finish either completes
	// or marks unknown and never leaves an active lease without an owner.
	defer response.finish()

	outReq := req.Request.Clone(proxy.WithBodyObserver(begin.Call.Context(), response))
	outReq.Body = io.NopCloser(bytes.NewReader(forwardBody))
	outReq.ContentLength = int64(len(forwardBody))
	// The transport must not replay this POST body outside the registered call.
	outReq.GetBody = nil

	g.log.Debug("model request",
		logger.RequestIDField(ctx),
		zap.String("provider", provider),
		zap.String("model", target.Name),
	)
	upstream.ServeHTTP(response, outReq)
	return provider, nil
}

// mapCatalogError translates catalog misses into stable model-layer errors.
func mapCatalogError(err error) error {
	switch {
	case errors.Is(err, ErrModelNotFound):
		return &Error{Status: http.StatusNotFound, Message: "model not found"}
	case errors.Is(err, ErrProviderNotFound):
		return &Error{Status: http.StatusInternalServerError, Message: "provider not configured"}
	default:
		return &Error{Status: http.StatusInternalServerError, Message: "failed to resolve model"}
	}
}

// mapTokenizeError preserves input errors while hiding unexpected internals.
func mapTokenizeError(err error) error {
	switch {
	case errors.Is(err, metering.ErrUnsupportedMedia),
		errors.Is(err, metering.ErrUnsupportedTools),
		errors.Is(err, metering.ErrInvalidRequest):
		return &Error{Status: http.StatusBadRequest, Message: err.Error()}
	case errors.Is(err, metering.ErrUnsupportedTokenizer):
		return &Error{Status: http.StatusInternalServerError, Message: "tokenizer not configured"}
	default:
		return &Error{Status: http.StatusInternalServerError, Message: "failed to estimate input tokens"}
	}
}

// writeReplay writes a stored non-stream response with its original status and
// safe headers. Call headers and request IDs already set by middleware are kept.
func writeReplay(writer http.ResponseWriter, replay *metering.Replay) error {
	for name, value := range replay.Headers {
		if strings.EqualFold(name, "Content-Length") || strings.EqualFold(name, "Transfer-Encoding") {
			continue
		}
		writer.Header().Set(name, value)
	}
	writer.Header().Set("Content-Length", strconv.Itoa(len(replay.Body)))
	writer.WriteHeader(replay.Status)
	_, err := writer.Write(replay.Body)
	return err
}
