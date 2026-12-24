// model.go 提供模型调用业务入口：解析显式注册模型、按模型参数配置编译统一请求、校验输入预算，
// 并将上游调用、Usage 计量与当前模型选择委托给对应基础设施。
// HTTP Handler 通过本服务完成 Chat、目录与选择，不直接接触模型参数、仓储或代理。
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

	"github.com/coustea/ModelGate/internal/llm"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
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
	ID              string   `json:"id"`
	Object          string   `json:"object"`
	OwnedBy         string   `json:"owned_by"`
	Inputs          []string `json:"inputs"`
	SupportsTools   bool     `json:"supports_tools"`
	ContextWindow   int      `json:"context_window"`
	MaxOutputTokens int      `json:"max_output_tokens"`
	InputBudget     int      `json:"input_budget"`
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

// ModelService 组合模型目录、Usage 记录器、供应商代理、用户选择存储与上下文安全比例，
// 是模型请求唯一的业务入口。构造后无内部可变状态，可并发处理请求；每个用户的当前模型
// 由 selection 持久化，服务层只解析并委托，不直接访问数据库或拼装上游协议。
type ModelService struct {
	catalog      *llm.Catalog
	usage        *metering.UsageRecorder
	proxies      map[string]http.Handler
	selection    repository.ModelSelectionStore
	budgets      map[string]metering.ContextBudget
	defaultModel string
	log          *zap.Logger
}

// ChatRequest 是 HTTP 层解析统一 JSON 后的输入与认证后的可信调用身份。
// Request 必须非 nil，提供客户端上下文与入站头元数据；Input 是请求唯一来源，
// 服务会按目标模型重新编译请求体而不再读取 Request.Body。UserID、APIKeyID、RunID、CallID
// 来自认证身份与请求头：身份决定计量与幂等作用域，RunID/CallID 关联调用与日志；
// SkipUsage 由 X-Usage-Mode: off 触发，跳过全部计量登记与幂等处理。
type ChatRequest struct {
	Request   *http.Request
	Input     llm.ChatRequest
	SkipUsage bool
	UserID    string
	APIKeyID  int64
	RunID     string
	CallID    string
}

// NewModelService 装配只读模型目录、Usage 计量记录器、供应商代理表、用户模型选择存储与默认模型。
// catalog、selection 与 proxies 必须非 nil，且 proxies 需覆盖目录中每个 Provider；本函数不解引用依赖也不验证覆盖。
// defaultModel 会去除首尾空白，留空时未指定模型的请求与 CurrentModel 将无法解析默认模型；
// safetyRatio 用于在启动时按模型目录批量计算输入预算，任一模预算非正都会返回错误并阻止启动；
// usage 在非 SkipUsage 路径必须非 nil。日志器由 logger.Default 归一，构造本身不产生外部副作用。
func NewModelService(catalog *llm.Catalog, usage *metering.UsageRecorder, proxies map[string]http.Handler, selection repository.ModelSelectionStore, defaultModel string, safetyRatio float64, baseLog *zap.Logger) (*ModelService, error) {
	// 目录与输入预算在启动时一次固化，避免列表、聊天和上下文估算各自重复推导并出现不一致结果。
	routes := catalog.Models()
	budgets := make(map[string]metering.ContextBudget, len(routes))
	for id, route := range routes {
		budget, err := metering.NewContextBudget(route.ContextWindow, route.MaxOutputTokens, safetyRatio)
		if err != nil {
			return nil, fmt.Errorf("model %s context budget: %w", id, err)
		}
		budgets[id] = budget
	}
	return &ModelService{
		catalog: catalog, usage: usage, proxies: proxies, selection: selection, budgets: budgets,
		defaultModel: strings.TrimSpace(defaultModel), log: logger.Default(baseLog),
	}, nil
}

// ListModels 返回显式登记的回答模型及其归一能力，不包含 Provider 连接或内部参数映射。
// 结果按 OwnedBy、ID 排序以保证稳定输出；Inputs 为副本，调用方可安全修改。调用方必须保证 catalog 非 nil。
func (s *ModelService) ListModels() []ModelInfo {
	// Catalog.Models 返回模型规格副本；响应只读取模型自身声明，不暴露内部参数映射。
	routes := s.catalog.Models()
	models := make([]ModelInfo, 0, len(routes))
	for _, route := range routes {
		// Inputs 复制一份，避免响应与共享目录共用底层数组；预算读取构造期固化的映射，保证与聊天预检一致。
		budget := s.budgets[route.ID]
		models = append(models, ModelInfo{
			ID: route.ID, Object: "model", OwnedBy: route.Provider,
			Inputs: append([]string(nil), route.Inputs...), SupportsTools: route.SupportsTools,
			ContextWindow: route.ContextWindow, MaxOutputTokens: route.MaxOutputTokens,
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
// 未选择或历史选择已下架时回退到默认模型；选择读取或默认模型解析错误原样返回。
// 只返回模型 ID，不携带能力信息或修改持久化状态。
func (s *ModelService) CurrentModel(ctx context.Context, userID string) (string, error) {
	target, err := s.currentTarget(ctx, userID)
	if err != nil {
		return "", err
	}
	return target.ID, nil
}

// currentTarget 解析 userID 当前选中的目录路由，返回包含能力、参数与路由信息的 Target。
// selection.Get 失败原样返回；保存的模型为空或在目录中已不存在时回退到 defaultModel，
// 若默认模型本身也无法解析则返回目录错误。该回退不会写回 selection。
func (s *ModelService) currentTarget(ctx context.Context, userID string) (llm.Target, error) {
	selected, err := s.selection.Get(ctx, userID)
	if err != nil {
		// 读取选择存储失败不能被静默当作未选择，必须原样返回让上层报告不可用。
		return llm.Target{}, err
	}
	if selected != "" {
		if target, err := s.catalog.Resolve(selected); err == nil {
			// 选择仍存在于显式目录时直接采用；Resolve 会去除首尾空白并带回完整模型参数。
			return target, nil
		}
	}
	// 未选择、历史选择已下架或格式失效时统一回退默认模型，避免永久卡在坏选择；不修改已存值。
	return s.catalog.Resolve(s.defaultModel)
}

// UpdateCurrentModel 校验 model 是当前显式目录中的可用模型后，把规范化 ID 持久化为 userID 的当前模型。
// 未知模型返回 400 业务错误（model is not available）；selection 写入失败返回 503 业务错误
// （model selection unavailable）。不会验证或修改已有 Usage 记录，也不影响正在进行的运行。
// 返回实际保存的规范化模型 ID。
func (s *ModelService) UpdateCurrentModel(ctx context.Context, userID, model string) (string, error) {
	// 只接受显式目录已登记的模型，未知或空白输入直接 400，不自动回退默认模型或创建新模型。
	target, err := s.catalog.Resolve(model)
	if err != nil {
		return "", &Error{Status: http.StatusBadRequest, Message: "model is not available"}
	}
	if err := s.selection.Update(ctx, userID, target.ID); err != nil {
		// 只在目录校验通过后写入规范 ID；存储失败映射 503 让客户端可重试，不返回内部细节。
		return "", &Error{Status: http.StatusServiceUnavailable, Message: "model selection unavailable"}
	}
	// 返回目录规范化后的公开 ID，客户端可据此更新当前状态。
	return target.ID, nil
}

// preparedChat 是一次聊天请求通过模型解析、请求编译与输入预算预检后的不可变结果。
// model/provider 是目录规范化名称与访问日志标签，upstream 是对应供应商代理 Handler，
// forwardBody 是已按目标模型参数编译的 JSON 请求体，facts 是预算内上下文事实。
// 字段在 prepareChat 成功返回后只读，供计量登记、代理转发与响应头包装复用。
type preparedChat struct {
	model       string
	provider    string
	upstream    http.Handler
	forwardBody []byte
	facts       metering.ContextFacts
}

// resolveTarget 解析本次请求的目标模型路由：空模型名读取当前用户选择，显式模型名从目录直接解析。
// 读取选择或解析默认模型失败返回 503；未知显式模型按目录错误映射为 404，不静默回退默认模型。
func (s *ModelService) resolveTarget(ctx context.Context, userID, modelName string) (llm.Target, error) {
	// 去除首尾空白，空值代表未指定并走用户当前模型；显式名称不自动回退默认模型。
	if strings.TrimSpace(modelName) == "" {
		target, err := s.currentTarget(ctx, userID)
		if err != nil {
			// 读取选择或解析默认模型失败映射 503，避免把基础设施故障误报为客户端 400。
			return llm.Target{}, &Error{Status: http.StatusServiceUnavailable, Message: "model selection unavailable"}
		}
		return target, nil
	}
	target, err := s.catalog.Resolve(modelName)
	if err != nil {
		// 显式模型必须存在于目录，未知模型不静默回退默认模型；交由 mapCatalogError 区分 404/500。
		return llm.Target{}, mapCatalogError(err)
	}
	return target, nil
}

// estimateInput 使用预构建的模型预算估算统一输入片段，返回预算、总 Token 与语义分桶。
// 输入契约错误映射 400，非预期估算故障映射 500，不向客户端泄露内部原因。
func (s *ModelService) estimateInput(target llm.Target, messages, tools []json.RawMessage, toolChoice json.RawMessage) (metering.ContextBudget, int, metering.ContextBreakdown, error) {
	budget, ok := s.budgets[target.ID]
	if !ok {
		// 构造期已为目录全部模型建立预算；缺失只可能来自内部装配错误，按 500 拒绝。
		return metering.ContextBudget{}, 0, metering.ContextBreakdown{}, &Error{Status: http.StatusInternalServerError, Message: "model context limits are invalid"}
	}
	// 估算直接消费同一组规范输入片段，不重新解析已编码的上游请求体。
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

// prepareChat 解析目标模型、编译统一请求并校验输入预算，返回可转发的不可变 preparedChat。
// 模型解析失败返回 503/404，请求编译或超预算返回 400，输入估算错误按契约映射，均不登记 Usage 或调用上游；
// 预检失败时仍保留已解析到的 provider 供访问日志使用。
func (s *ModelService) prepareChat(ctx context.Context, req ChatRequest) (preparedChat, error) {
	target, err := s.resolveTarget(ctx, req.UserID, req.Input.Model)
	if err != nil {
		return preparedChat{}, err
	}
	// 先记录已解析的模型、供应商与代理，后续预检失败时返回值仍能携带 provider 供访问日志标记。
	prepared := preparedChat{
		model: target.ID, provider: target.Provider,
		upstream: s.proxies[target.Provider],
	}
	// 统一请求只在 llm 层按目标模型参数配置编译一次；未声明的可选控制由模型参数忽略。
	forwardBody, err := llm.CompileRequest(&req.Input, target)
	if err != nil {
		// 必需能力缺失或非法 max_output_tokens 等编译错误直接作为 400 返回，不调用上游。
		return prepared, &Error{Status: http.StatusBadRequest, Message: err.Error()}
	}
	budget, inputTokens, breakdown, err := s.estimateInput(target, req.Input.Messages, req.Input.Tools, req.Input.ToolChoice)
	if err != nil {
		return prepared, err
	}
	// 先生成上下文事实供所有成功响应共享；超预算时也使用其中的 InputBudget 构造错误消息。
	facts := budget.FactsWithBreakdown(inputTokens, breakdown)
	if budget.Exceeds(inputTokens) {
		// 超预算必须在登记调用与访问上游前拒绝；Code 属于对外协议约定，客户端据此识别上下文超限。
		return prepared, &Error{
			Status:  http.StatusBadRequest,
			Message: fmt.Sprintf("input tokens %d exceed input budget %d", inputTokens, facts.InputBudget),
			Code:    "context_length_exceeded",
		}
	}
	// 只有全部预检通过后才填充可转发请求体与上下文事实，失败结果不会带出半成品。
	prepared.forwardBody = forwardBody
	prepared.facts = facts
	return prepared, nil
}

// EstimateContext 无状态估算输入 Token 与分桶构成；超预算仍正常返回 exceeds=true，供调用方决定压缩时机。
func (s *ModelService) EstimateContext(ctx context.Context, req ContextEstimateRequest) (ContextEstimateResult, error) {
	target, err := s.resolveTarget(ctx, req.UserID, req.Model)
	if err != nil {
		return ContextEstimateResult{}, err
	}
	budget, inputTokens, breakdown, err := s.estimateInput(target, req.Messages, req.Tools, req.ToolChoice)
	if err != nil {
		return ContextEstimateResult{}, err
	}
	return ContextEstimateResult{
		Model:         target.ID,
		InputTokens:   inputTokens,
		InputBudget:   budget.InputLimit(),
		ContextWindow: target.ContextWindow,
		Exceeds:       budget.Exceeds(inputTokens),
		Breakdown:     breakdown,
	}, nil
}

// Chat 执行一次模型调用：预检完成后按计量模式选择直通、重放或带 Pending 登记的上游调用。
// req.Request 与 writer 必须非 nil；返回的 provider 用于访问日志，预检失败时仍返回已解析到的 provider。
// 返回的 error 是交给 Handler 映射统一错误响应的业务错误；上游代理的传输与响应错误由代理或
// ResponseWriter 封装为 OpenAI 错误体，不作为 error 返回。所有响应路径共用一次上下文事实包装，
// 保证最终 2xx 响应头规则一致。
func (s *ModelService) Chat(req ChatRequest, writer http.ResponseWriter) (string, error) {
	// 统一从原始请求取上下文：预检与上游取消继承客户端取消信号，
	// 计量登记与结算写库脱离客户端取消并受独立写超时约束。
	ctx := req.Request.Context()
	prepared, err := s.prepareChat(ctx, req)
	if err != nil {
		// 预检错误直接返回；prepared.provider 可能已在解析模型后填入，必须原样交给访问日志。
		return prepared.provider, err
	}
	// 在任何响应写出前包装一次上下文事实，使直通、重放与计量路径都遵守只在最终 2xx 写头的规则。
	writer = metering.WithContextFacts(writer, prepared.facts)
	if req.SkipUsage {
		// X-Usage-Mode: off 对应的直通路径：不登记 pending、不查重放、不写 Usage，也不产生幂等冲突。
		return s.forwardUnmetered(ctx, req, prepared, writer)
	}
	begin, err := s.beginMeteredCall(ctx, req, prepared)
	if err != nil {
		return prepared.provider, err
	}
	if begin.Replay != nil {
		// 幂等重放直接写快照，不调用上游也不新增 Usage；写出失败只记日志，因为响应可能已开始且不能再次调用上游。
		if err := metering.WriteReplay(writer, begin.Replay); err != nil {
			s.log.Error("write replayed response failed",
				logger.RequestIDField(ctx), zap.String("call_id", req.CallID), zap.Error(err))
		}
		return prepared.provider, nil
	}
	// 非重放路径进入带 Pending 计量的代理调用；serveMetered 负责终态结算并返回 provider。
	return s.serveMetered(ctx, req, prepared, begin.Call, writer)
}

// forwardUnmetered 将 SkipUsage 请求（HTTP 层由 X-Usage-Mode: off 触发）直通到已选供应商。
// 不登记 pending、不做幂等判定、不写 Usage 或重放记录；同一请求重试会再次调用上游。
// req.Request 与 prepared.upstream 必须非 nil；上游传输错误由代理错误处理器写出响应，
// 本方法只返回用于访问日志的 provider，不返回该错误。
func (s *ModelService) forwardUnmetered(ctx context.Context, req ChatRequest, prepared preparedChat, writer http.ResponseWriter) (string, error) {
	// 以编译后的 body 构造一次性出站请求并保留客户端取消上下文；直通路径没有计费租约取消。
	outReq := newUpstreamRequest(req.Request, req.Request.Context(), prepared.forwardBody)
	s.log.Debug("non-metered model request",
		logger.RequestIDField(ctx),
		zap.String("provider", prepared.provider),
		zap.String("model", prepared.model),
	)
	// 直通路径不挂载响应体观察器、不结算 Usage，只负责把编译后的请求交给供应商代理。
	// 上下文事实由 Chat 统一包装的响应写出器在最终 2xx 写入，直通路径无需自行处理。
	prepared.upstream.ServeHTTP(writer, outReq)
	return prepared.provider, nil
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
		Model:     prepared.model,
		Provider:  prepared.provider,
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
		// Body 是 CompileRequest 生成的合法 JSON，ErrInvalidRequest 只在携带 Call-ID 时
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

// serveMetered 为已登记的 pending Call 构造结算上下文、响应观察写出器和带响应体观察钩子的出站请求，
// 再通过对应供应商代理调用上游并返回 provider。调用方必须保证 req.Request、prepared.upstream、
// call 与 writer 非 nil；deferred Finish 会尝试把本次 Call 转为 completed 或 unknown，
// 持久化失败时停止心跳并由租约过期回收兜底；上游传输错误由代理错误处理器或 ResponseWriter
// 写出错误响应，不作为 error 返回。
func (s *ModelService) serveMetered(ctx context.Context, req ChatRequest, prepared preparedChat, call *metering.Call, writer http.ResponseWriter) (string, error) {
	// 结算器复用本次调用的上下文事实、记录器与日志字段；RequestCtx 指向客户端原始上下文，
	// 与可被租约取消的 Call.Context 区分，供写出器判断客户端是否已断开。
	settlement := &metering.CallSettlement{
		RequestCtx: req.Request.Context(),
		Call:       call,
		Facts:      prepared.facts,
		Recorder:   s.usage,
		// Meta 供 CallSettlement.LogFields 生成调用日志字段；重放条件由 Call 与 UsageRecorder 判定，不读取 Meta。
		// Model/Provider 来自已解析目录，RunID/CallID 来自请求头。
		Meta: metering.CallMetadata{
			Model: prepared.model, Provider: prepared.provider,
			RunID: req.RunID, CallID: req.CallID,
		},
		Log: s.log,
	}
	// 用请求流式标志决定观察模式；写出器包裹在 contextFactsWriter 外层，最终 2xx 仍会注入上下文事实头。
	response := metering.NewResponseWriter(writer, settlement, req.Input.Stream)
	// BeginCall 之后的每条路径都必须结束调用：defer Finish 尝试完成或标记 unknown；
	// 持久化失败时停止心跳，留待租约过期后由后台恢复把 pending 行转为 unknown。
	defer response.Finish()

	// 出站请求使用 Call 的上下文而非原始请求上下文，租约续期失败时会取消上游生成；
	// 通过 BodyObserver 包装响应体，让写出器区分上游干净结束与传输中断。
	outReq := newUpstreamRequest(req.Request, proxy.WithBodyObserver(call.Context(), response.ObserveBody), prepared.forwardBody)
	s.log.Debug("model request",
		logger.RequestIDField(ctx),
		zap.String("provider", prepared.provider),
		zap.String("model", prepared.model),
	)
	// 代理通过 response 写出上游响应或统一错误体；无论成功失败都返回 provider 与 nil，终态结算及持久化失败兜底由 defer Finish 负责。
	prepared.upstream.ServeHTTP(response, outReq)
	return prepared.provider, nil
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

// mapCatalogError 将目录解析错误映射为面向客户端的业务错误：未知模型返回 404 "model not found"，
// 其余目录内部错误返回 500 通用消息，不向客户端暴露底层错误文本或模型输入值。
func mapCatalogError(err error) error {
	switch {
	case errors.Is(err, llm.ErrModelNotFound):
		// 目录对未知模型明确返回 ErrModelNotFound（Resolve 包装），映射为 404，不回显输入模型名。
		return &Error{Status: http.StatusNotFound, Message: "model not found"}
	default:
		// 非预期目录错误统一 500 通用消息，避免泄露内部实现细节。
		return &Error{Status: http.StatusInternalServerError, Message: "failed to resolve model"}
	}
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
