// model.go 提供聊天请求的业务编排：解析目标模型规格、按厂商编译请求体、校验输入预算，
// 并把编译后的请求交给启动时构建的厂商反向代理，同时衔接 Usage 计量与用户模型选择。
// HTTP Handler 只解析请求与映射错误；上游认证、请求头改写与响应处理均由 internal/provider 与 internal/proxy 完成。
package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/provider"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/repository"
	"go.uber.org/zap"
)

// Error 是带 HTTP 状态码的业务错误，HTTP Handler 将其翻译为统一错误响应。
// Message 与 Code 面向客户端（Code 可为空，例如协议级 context_length_exceeded）；
// 底层存储或上游错误只记日志，不包装进该结构，避免泄露内部细节。
type Error struct {
	Status  int
	Message string
	Code    string
}

// Error 返回向客户端展示的 Message；内部原因另行记录日志，不通过错误链暴露。
func (e *Error) Error() string { return e.Message }

// ModelInfo 是模型目录里的回答模型及其归一能力，不包含内部参数映射路径。
type ModelInfo struct {
	ID              string `json:"id"`
	Object          string `json:"object"`
	OwnedBy         string `json:"owned_by"`
	Vision          bool   `json:"vision"`
	ContextWindow   int    `json:"context_window"`
	MaxOutputTokens int    `json:"max_output_tokens"`
	InputBudget     int    `json:"input_budget"`
}

// ContextEstimateRequest 是无状态上下文估算请求；不调上游、不记 Usage、不占限流。
type ContextEstimateRequest struct {
	UserID     string
	Model      string
	Messages   []json.RawMessage
	Tools      []json.RawMessage
	ToolChoice json.RawMessage
}

// ContextEstimateResult 返回指定模型下的输入 Token 估算、预算上限与语义分桶明细。
type ContextEstimateResult struct {
	Model         string                    `json:"model"`
	InputTokens   int                       `json:"input_tokens"`
	InputBudget   int                       `json:"input_budget"`
	ContextWindow int                       `json:"context_window"`
	Exceeds       bool                      `json:"exceeds"`
	Breakdown     metering.ContextBreakdown `json:"breakdown"`
}

// ModelService 组合模型规格索引、厂商代理、Usage 记录器、用户选择存储与上下文安全比例，
// 是聊天与模型目录请求的唯一业务入口；每个厂商只持有一个启动期构建好的反向代理处理器。
type ModelService struct {
	models      map[string]config.ModelSpec
	proxies     map[string]http.Handler
	usage       *metering.UsageRecorder
	selection   repository.ModelSelectionStore
	budgets     map[string]metering.ContextBudget
	defaultSpec config.ModelSpec
	log         *zap.Logger
}

// ChatRequest 是 HTTP 层解析统一 JSON 后的输入与认证后的可信调用身份。
// Request 必须非 nil，提供客户端上下文与入站头元数据；Input 是请求唯一来源，
// 服务会按目标模型重新编译请求体而不再读取 Request.Body。UserID、APIKeyID、RunID、CallID
// 来自认证身份与请求头：身份决定计量与幂等作用域，RunID/CallID 关联调用与日志；
// SkipUsage 由 X-Usage-Mode: off 触发，跳过全部计量登记与幂等处理。
type ChatRequest struct {
	Request   *http.Request
	Input     provider.ChatRequest
	SkipUsage bool
	UserID    string
	APIKeyID  int64
	RunID     string
	CallID    string
}

// NewModelService 装配模型规格索引、厂商代理映射与输入预算表。
// registry 必须已经过 config.LoadModels 校验且声明存在于目录中的默认模型；proxies 必须覆盖每个模型引用的厂商，
// 缺失时返回错误阻止启动；safetyRatio 用于按模型规格批量计算输入预算，任一模型预算非正都会返回错误。
func NewModelService(registry *config.ModelRegistry, proxies map[string]http.Handler, usage *metering.UsageRecorder, selection repository.ModelSelectionStore, safetyRatio float64, baseLog *zap.Logger) (*ModelService, error) {
	if registry == nil {
		// 目录是模型列表、路由与预算的唯一来源，缺失时拒绝装配而不是在调用期空指针。
		return nil, fmt.Errorf("model registry is required")
	}
	// 模型索引与输入预算在启动时一次固化，避免列表、聊天和上下文估算各自重复推导并出现不一致结果。
	models := make(map[string]config.ModelSpec, len(registry.Models))
	budgets := make(map[string]metering.ContextBudget, len(registry.Models))
	for _, spec := range registry.Models {
		if proxies[spec.Provider] == nil {
			return nil, fmt.Errorf("model %s provider %s has no upstream proxy", spec.ID, spec.Provider)
		}
		budget, err := metering.NewContextBudget(spec.ContextWindow, spec.MaxOutputTokens, safetyRatio)
		if err != nil {
			return nil, fmt.Errorf("model %s context budget: %w", spec.ID, err)
		}
		models[spec.ID] = spec
		budgets[spec.ID] = budget
	}
	// 默认模型在装配期解析为只读规格，运行期不再重复查 map 或处理缺失默认模型的失败分支。
	defaultSpec, ok := models[strings.TrimSpace(registry.Default)]
	if !ok {
		return nil, fmt.Errorf("default model %s is not registered", registry.Default)
	}
	return &ModelService{
		models: models, proxies: proxies, usage: usage, selection: selection, budgets: budgets,
		defaultSpec: defaultSpec, log: logger.Default(baseLog),
	}, nil
}

// lookup 按公开模型名查找模型规格；查询值去首尾空白以与配置归一化规则一致。
func (s *ModelService) lookup(model string) (config.ModelSpec, bool) {
	spec, ok := s.models[strings.TrimSpace(model)]
	return spec, ok
}

// ListModels 返回显式登记的回答模型及其归一能力，不包含 Provider 连接或内部参数映射。
// 结果按 OwnedBy、ID 排序以保证稳定输出。
func (s *ModelService) ListModels() []ModelInfo {
	models := make([]ModelInfo, 0, len(s.models))
	for _, spec := range s.models {
		budget := s.budgets[spec.ID]
		models = append(models, ModelInfo{
			ID: spec.ID, Object: "model", OwnedBy: spec.Provider,
			Vision:        spec.Vision,
			ContextWindow: spec.ContextWindow, MaxOutputTokens: spec.MaxOutputTokens,
			InputBudget: budget.InputLimit(),
		})
	}
	// map 遍历顺序不确定，按供应商和公开模型 ID 排序保证列表响应稳定、便于客户端比较与缓存。
	sort.Slice(models, func(i, j int) bool {
		if models[i].OwnedBy != models[j].OwnedBy {
			return models[i].OwnedBy < models[j].OwnedBy
		}
		return models[i].ID < models[j].ID
	})
	return models
}

// CurrentModel 返回 userID 当前生效的公开模型 ID：已保存选择仍在目录时使用该选择，
// 未选择或选择不在当前目录时使用启动默认模型；选择读取错误原样返回。
// 只返回模型 ID，不携带能力信息或修改持久化状态。
func (s *ModelService) CurrentModel(ctx context.Context, userID string) (string, error) {
	spec, err := s.currentSpec(ctx, userID)
	if err != nil {
		return "", err
	}
	return spec.ID, nil
}

// currentSpec 解析 userID 当前选中的模型规格：选择存储只保存模型 ID，
// 未选择或已不在目录中时使用装配期固化的 defaultSpec；选择读取错误原样返回。
func (s *ModelService) currentSpec(ctx context.Context, userID string) (config.ModelSpec, error) {
	selected, err := s.selection.Get(ctx, userID)
	if err != nil {
		return config.ModelSpec{}, err
	}
	if spec, ok := s.lookup(selected); ok {
		return spec, nil
	}
	// 保存的选择可能来自已下架模型；统一使用默认规格，不修改持久化值也不阻断当前请求。
	return s.defaultSpec, nil
}

// UpdateCurrentModel 校验 model 是当前显式目录中的可用模型后，把规范化 ID 持久化为 userID 的当前模型。
func (s *ModelService) UpdateCurrentModel(ctx context.Context, userID, model string) (string, error) {
	spec, ok := s.lookup(model)
	if !ok {
		return "", &Error{Status: http.StatusBadRequest, Message: "model is not available"}
	}
	if err := s.selection.Update(ctx, userID, spec.ID); err != nil {
		return "", &Error{Status: http.StatusServiceUnavailable, Message: "model selection unavailable"}
	}
	return spec.ID, nil
}

// preparedChat 是一次聊天请求通过模型解析、厂商请求编译与输入预算预检后的不可变结果。
type preparedChat struct {
	spec        config.ModelSpec
	proxy       http.Handler
	forwardBody []byte
	facts       metering.ContextFacts
}

// resolveSpec 解析本次请求的目标模型规格：空模型名读取用户当前选择，显式模型名直接查规格索引。
// 选择存储读取失败映射为 503，未知显式模型映射为 404。
func (s *ModelService) resolveSpec(ctx context.Context, userID, modelName string) (config.ModelSpec, error) {
	if strings.TrimSpace(modelName) == "" {
		spec, err := s.currentSpec(ctx, userID)
		if err != nil {
			return config.ModelSpec{}, &Error{Status: http.StatusServiceUnavailable, Message: "model selection unavailable"}
		}
		return spec, nil
	}
	spec, ok := s.lookup(modelName)
	if !ok {
		return config.ModelSpec{}, &Error{Status: http.StatusNotFound, Message: "model not found"}
	}
	return spec, nil
}

// estimateInput 使用预构建的模型预算估算统一输入片段，返回预算、总 Token 与语义分桶。
func (s *ModelService) estimateInput(spec config.ModelSpec, messages, tools []json.RawMessage, toolChoice json.RawMessage) (metering.ContextBudget, int, metering.ContextBreakdown, error) {
	budget, ok := s.budgets[spec.ID]
	if !ok {
		return metering.ContextBudget{}, 0, metering.ContextBreakdown{}, &Error{Status: http.StatusInternalServerError, Message: "model context limits are invalid"}
	}
	inputTokens, breakdown, err := metering.EstimateInputBreakdown(metering.Input{
		Messages:   messages,
		Tools:      tools,
		ToolChoice: toolChoice,
	})
	if err != nil {
		return metering.ContextBudget{}, 0, metering.ContextBreakdown{}, mapInputTokenError(err)
	}
	return budget, inputTokens, breakdown, nil
}

// prepareChat 解析目标模型、按厂商编译请求体并校验输入预算，返回可直接转发的 preparedChat。
func (s *ModelService) prepareChat(ctx context.Context, req ChatRequest) (preparedChat, error) {
	spec, err := s.resolveSpec(ctx, req.UserID, req.Input.Model)
	if err != nil {
		return preparedChat{}, err
	}
	prepared := preparedChat{
		spec:  spec,
		proxy: s.proxies[spec.Provider],
	}
	forwardBody, err := provider.Compile(spec, &req.Input)
	if err != nil {
		return prepared, &Error{Status: http.StatusBadRequest, Message: err.Error()}
	}
	budget, inputTokens, breakdown, err := s.estimateInput(spec, req.Input.Messages, req.Input.Tools, req.Input.ToolChoice)
	if err != nil {
		return prepared, err
	}
	facts := budget.FactsWithBreakdown(inputTokens, breakdown)
	if budget.Exceeds(inputTokens) {
		return prepared, &Error{
			Status:  http.StatusBadRequest,
			Message: fmt.Sprintf("input tokens %d exceed input budget %d", inputTokens, facts.InputBudget),
			Code:    "context_length_exceeded",
		}
	}
	prepared.forwardBody = forwardBody
	prepared.facts = facts
	return prepared, nil
}

// EstimateContext 无状态估算输入 Token 与分桶构成；超预算仍正常返回 exceeds=true，供调用方决定压缩时机。
func (s *ModelService) EstimateContext(ctx context.Context, req ContextEstimateRequest) (ContextEstimateResult, error) {
	spec, err := s.resolveSpec(ctx, req.UserID, req.Model)
	if err != nil {
		return ContextEstimateResult{}, err
	}
	budget, inputTokens, breakdown, err := s.estimateInput(spec, req.Messages, req.Tools, req.ToolChoice)
	if err != nil {
		return ContextEstimateResult{}, err
	}
	return ContextEstimateResult{
		Model:         spec.ID,
		InputTokens:   inputTokens,
		InputBudget:   budget.InputLimit(),
		ContextWindow: spec.ContextWindow,
		Exceeds:       budget.Exceeds(inputTokens),
		Breakdown:     breakdown,
	}, nil
}

// Chat 执行一次模型调用：模型解析、厂商请求编译与预算预检完成后，按计量开关选择直通或
// 带 Pending 登记的转发；两种路径共用同一份出站请求构造与厂商代理调用。
// req.Request 与 writer 必须非 nil；返回的 provider 用于访问日志，预检失败时仍返回已解析到的厂商。
// 返回的 error 是交给 Handler 映射统一错误响应的业务错误；上游传输与响应错误由代理或
// ResponseWriter 写出错误体，不作为 error 返回。
func (s *ModelService) Chat(req ChatRequest, writer http.ResponseWriter) (string, error) {
	// 预检与上游取消继承客户端取消信号；计量登记与结算写库脱离客户端取消并受独立写超时约束。
	ctx := req.Request.Context()
	prepared, err := s.prepareChat(ctx, req)
	if err != nil {
		// 预检错误直接返回；prepared.spec 可能已在解析模型后填入，必须原样交给访问日志。
		return prepared.spec.Provider, err
	}
	// 在任何响应写出前包装一次上下文事实，使直通、重放与计量路径都遵守只在最终 2xx 写头的规则。
	writer = metering.WithContextFacts(writer, prepared.facts)
	outCtx := ctx
	if !req.SkipUsage {
		begin, err := s.beginMeteredCall(ctx, req, prepared)
		if err != nil {
			return prepared.spec.Provider, err
		}
		if begin.Replay != nil {
			// 幂等重放直接写快照，不调用上游也不新增 Usage；写出失败只记日志，因为响应可能已开始且不能再次调用上游。
			if err := metering.WriteReplay(writer, begin.Replay); err != nil {
				s.log.Error("write replayed response failed",
					logger.RequestIDField(ctx), zap.String("call_id", req.CallID), zap.Error(err))
			}
			return prepared.spec.Provider, nil
		}
		// 结算器复用本次调用的上下文事实、记录器与日志字段；RequestCtx 指向客户端原始上下文，
		// 与可被租约取消的 Call.Context 区分，供写出器判断客户端是否已断开。
		settlement := &metering.CallSettlement{
			RequestCtx: req.Request.Context(),
			Call:       begin.Call,
			Facts:      prepared.facts,
			Recorder:   s.usage,
			// Meta 供 CallSettlement.LogFields 生成调用日志字段；重放条件由 Call 与 UsageRecorder 判定，不读取 Meta。
			Meta: metering.CallMetadata{
				Model: prepared.spec.ID, Provider: prepared.spec.Provider,
				RunID: req.RunID, CallID: req.CallID,
			},
			Log: s.log,
		}
		// 用请求流式标志决定观察模式；写出器包裹在 contextFactsWriter 外层，最终 2xx 仍会注入上下文事实头。
		response := metering.NewResponseWriter(writer, settlement, req.Input.Stream)
		// BeginCall 之后的每条路径都必须结束调用：defer Finish 尝试完成或标记 unknown；
		// 持久化失败时停止心跳，留待租约过期后由后台恢复把 pending 行转为 unknown。
		defer response.Finish()
		writer = response
		// 出站请求使用 Call 的上下文而非原始请求上下文，租约续期失败时会取消上游生成；
		// 通过 BodyObserver 包装响应体，让写出器区分上游干净结束与传输中断。
		outCtx = proxy.WithBodyObserver(begin.Call.Context(), response.ObserveBody)
	}
	// 每次转发都用编译后的请求体构造一次性出站请求；直通路径没有计费租约取消，沿用客户端上下文。
	outReq := newUpstreamRequest(req.Request, outCtx, prepared.forwardBody)
	s.log.Debug("model request",
		logger.RequestIDField(ctx),
		zap.String("provider", prepared.spec.Provider),
		zap.String("model", prepared.spec.ID),
	)
	// 代理写出上游响应或统一错误体；终态结算及持久化失败兜底由 defer Finish 负责。
	prepared.proxy.ServeHTTP(writer, outReq)
	return prepared.spec.Provider, nil
}

// beginMeteredCall 在调用上游前通过 UsageRecorder 登记 pending 或取得幂等重放指令。
// 成功时返回包含新建 Call 或 Replay 的 BeginResult；错误映射为业务错误：幂等冲突 409、
// 请求体无法计算指纹 400、其余存储或状态不确定错误统一 503 并记内部日志。
// 调用方在返回错误时必须停止，不得在状态未确认时调用上游。
func (s *ModelService) beginMeteredCall(ctx context.Context, req ChatRequest, prepared preparedChat) (metering.BeginResult, error) {
	// metering 拥有指纹计算、Pending 插入、冲突查询、重放与所有幂等判定。
	// 任何错误都必须在上游调用前停止：冲突映射 409、请求体指纹无效映射 400，
	// 其余存储或状态不确定错误映射 503，避免不确定状态下重复调用上游。
	// 传入认证身份与已编译请求体：Body 供 metering 在存在 X-Call-ID 时计算请求指纹，
	// Streaming/Model/Provider 与作用域、关联 ID 等字段写入 pending 记录。
	begin, err := s.usage.BeginCall(ctx, metering.CallRequest{
		RunID:     req.RunID,
		CallID:    req.CallID,
		RequestID: logger.RequestID(ctx),
		UserID:    req.UserID,
		APIKeyID:  req.APIKeyID,
		Model:     prepared.spec.ID,
		Provider:  prepared.spec.Provider,
		Streaming: req.Input.Stream,
		Body:      prepared.forwardBody,
	})
	if err == nil {
		// 新建 Call 或可重放快照都视为成功，由 Chat 按 BeginResult 继续分流。
		return begin, nil
	}
	var conflict *metering.CallConflict
	if errors.As(err, &conflict) {
		// CallConflict 是面向用户的安全幂等冲突，消息由 metering 生成，可直接作为 409 返回。
		return metering.BeginResult{}, &Error{Status: http.StatusConflict, Message: conflict.Message}
	}
	if errors.Is(err, metering.ErrInvalidRequest) {
		// Body 是 provider.Compile 生成的合法 JSON，ErrInvalidRequest 只在携带 Call-ID 时
		// 指纹规范化失败才出现，属正常不可达的内部不变量异常；此处仅作防御性 400 映射并停止，不能继续调用上游。
		return metering.BeginResult{}, &Error{Status: http.StatusBadRequest, Message: "invalid request body"}
	}
	// 仅记录未预期的状态或存储故障；不把底层错误返回客户端，避免泄露数据库细节。
	s.log.Error("register pending usage failed",
		logger.RequestIDField(ctx),
		zap.String("call_id", req.CallID),
		zap.String("run_id", req.RunID),
		zap.Error(err),
	)
	// 状态不确定必须 fail-closed 返回 503，客户端可重试；绝不在未登记 pending 时调用上游。
	return metering.BeginResult{}, &Error{Status: http.StatusServiceUnavailable, Message: "usage state unavailable"}
}

// newUpstreamRequest 克隆上游请求并替换为编译后的请求体，返回可交给供应商代理的单次请求。
// request 与 ctx 必须非 nil；body 是该次调用完整编译结果，返回请求只读取它一次，转发期间不得修改。
// 清除 GetBody、TransferEncoding 与 Trailer 元数据，传输层不得在已登记调用之外重放这个 POST 请求体，
// 避免客户端私有头通过 trailer 绕过出站头白名单，也保证带幂等登记的调用不被底层自动重试。
func newUpstreamRequest(request *http.Request, ctx context.Context, body []byte) *http.Request {
	// Clone 保留方法、URL、头与 Host 并绑定调用上下文；头表独立，后续删除不会影响客户端原请求。
	outReq := request.Clone(ctx)
	// 用完整编译体替代客户端原始 Body；NopCloser 隐藏底层类型，只暴露一次顺序读取。
	outReq.Body = io.NopCloser(bytes.NewReader(body))
	// 显式长度让 Transport 以定长而非 chunked 发送，上游与代理观察到的请求体描述一致。
	outReq.ContentLength = int64(len(body))
	// 禁止 net/http 在重试或重定向时自动重放 POST 请求体，保护 X-Call-ID 幂等不被绕过。
	outReq.GetBody = nil
	// 丢弃客户端声明的 chunked 传输方式，按新 Body 长度重新确定传输描述。
	outReq.TransferEncoding = nil
	// 清空入站 Trailer 字段，避免代理收尾时把客户端声明的 trailer 发送到上游。
	outReq.Trailer = nil
	// 自定义代理或传输若直接读取 Clone 出的头表，也不能看到客户端声明的 Trailer。
	outReq.Header.Del("Trailer")
	return outReq
}

// mapInputTokenError 将 Chat 预检的输入估算错误映射为业务错误：
// ErrUnsupportedMedia 与 ErrInvalidRequest 是客户端输入契约错误，保留 err.Error() 作为 400 消息；
// 其余非预期内部错误隐藏为通用 500 消息，不返回底层原因。
func mapInputTokenError(err error) error {
	switch {
	case errors.Is(err, metering.ErrUnsupportedMedia),
		errors.Is(err, metering.ErrInvalidRequest):
		// 两类哨兵错误代表请求内容不被支持或结构非法，属于 400；具体契约原因便于客户端修正输入。
		return &Error{Status: http.StatusBadRequest, Message: err.Error()}
	default:
		// 未知错误说明估算器内部故障，隐藏细节返回通用 500。
		return &Error{Status: http.StatusInternalServerError, Message: "failed to estimate input tokens"}
	}
}
