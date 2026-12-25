// model.go 提供聊天、模型目录和当前模型切换 HTTP 端点。
// Handler 只解析统一请求并调用 ModelService，不解析模型参数、不检查模型参数，也不接触上游；
// 聊天端点保持 OpenAI 协议成功体与错误体，模型目录/选择作为普通 JSON 接口使用统一响应信封。
package handler

import (
	"encoding/json"
	"errors"
	"net/http"

	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/provider"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
)

// modelListResponse 是唯一模型目录结构；data 只来自显式登记的回答模型。
type modelListResponse struct {
	Object  string              `json:"object"`
	Data    []service.ModelInfo `json:"data"`
	Current string              `json:"current"`
}

// selectModelRequest 是模型切换请求体。
type selectModelRequest struct {
	Model string `json:"model"`
}

// modelSelectionResponse 是模型切换成功后的当前模型响应。
type modelSelectionResponse struct {
	Current string `json:"current"`
}

// ChatCompletions 解码唯一公开请求并交给模型服务完成编译、上游调用与计量。
// 请求体上限为 maxChatRequestBytes；路由链已启用 OpenAI 错误体并经 APIKeyAuth 写入身份（UserID 与 APIKeyID）。
// X-Run-ID/X-Call-ID 作为计量幂等关联键传入；仅显式 X-Usage-Mode: off 跳过全部计量与幂等/重放流程并直接转发上游。
// 成功响应由 ModelService 直接写入 c.Writer；失败时业务错误沿用状态码与稳定 code，其余统一 500 OpenAI 错误体。
func ChatCompletions(models *service.ModelService) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 有大小上限解码聊天请求体；失败时 decodeJSONBody 已写出错误响应（当前路由已启用 OpenAI 错误体）。
		var request provider.ChatRequest
		if !decodeJSONBody(c, maxChatRequestBytes, &request) {
			return
		}
		// APIKeyAuth 已把 Key 归属用户与 Key ID 写入上下文；缺失时 RequireIdentity 写出 401，不继续转发上游。
		identity, ok := middleware.RequireIdentity(c)
		if !ok {
			return
		}
		// 仅显式 X-Usage-Mode: off 跳过全部计量、幂等与重放并直接转发上游，缺失或其他值一律走计量路径，避免误关用量记录。
		usageMode := c.GetHeader("X-Usage-Mode")
		// Request 提供客户端上下文与入站头克隆，输入、身份、Run/Call 关联键与计量开关一起交给 service；
		// 编译、上游调用、计量和响应写出全部由 service 负责，Handler 不接触上游。
		provider, err := models.Chat(service.ChatRequest{
			Request:   c.Request,
			Input:     request,
			SkipUsage: usageMode == "off",
			UserID:    identity.UserID,
			APIKeyID:  identity.APIKeyID,
			RunID:     c.GetHeader("X-Run-ID"),
			CallID:    c.GetHeader("X-Call-ID"),
		}, c.Writer)
		// 预检阶段已解析出模型时也要回填实际供应商供访问日志关联，失败路径同样可能返回 provider。
		if provider != "" {
			middleware.SetProvider(c, provider)
		}
		// 成功路径（含流式响应、重放与直通）已由 service 写完响应体，Handler 不能再写任何内容。
		if err == nil {
			return
		}
		// service.Error 携带已确定的 HTTP 状态码、用户可见消息与可选稳定 code，按 OpenAI 错误体原样写回。
		var svcErr *service.Error
		if errors.As(err, &svcErr) {
			response.OpenAIError(c.Writer, svcErr.Status, svcErr.Message, svcErr.Code)
			return
		}
		// 非业务错误兜底返回通用 500，不向客户端泄露实现细节；本分支不记录 err，当前服务错误路径均返回 service.Error。
		response.OpenAIError(c.Writer, http.StatusInternalServerError, "internal server error", "")
	}
}

// ListModels 返回仅由显式注册表构建的回答模型与当前用户模型。
// 路由使用 API Key 鉴权，身份由 APIKeyAuth 写入；目录只暴露显式登记模型能力，不含 Provider 连接或模型参数。
// 选择存储读取失败返回 503，不掩盖为默认模型；普通 JSON 接口使用统一信封。
func ListModels(models *service.ModelService) gin.HandlerFunc {
	return func(c *gin.Context) {
		// APIKeyAuth 已写入 Key 归属用户，身份缺失时 currentUser 已写出 401。
		userID, ok := currentUser(c)
		if !ok {
			return
		}
		// 读取用户选择；未选择或选择不在当前目录时由 service 使用启动默认模型；存储读取失败返回 err。
		current, err := models.CurrentModel(c.Request.Context(), userID)
		if err != nil {
			// 选择存储读取失败时返回 503，避免用默认模型掩盖存储故障。
			response.Error(c, http.StatusServiceUnavailable, "model selection unavailable")
			return
		}
		// Object 固定为 list 以兼容 OpenAI 模型目录形状，Data 只包含显式注册的回答模型，Current 是该用户当前生效模型。
		response.Success(c, http.StatusOK, modelListResponse{
			Object: "list", Data: models.ListModels(), Current: current,
		})
	}
}

// estimateContextRequest 是无状态上下文估算请求体。
type estimateContextRequest struct {
	Model      string            `json:"model"`
	Messages   []json.RawMessage `json:"messages"`
	Tools      []json.RawMessage `json:"tools"`
	ToolChoice json.RawMessage   `json:"tool_choice"`
}

// respondServiceError 把 service.Error 按其状态码与消息写入统一错误信封；其他错误使用 fallback 写 500。
// 调用后响应已写出，调用方必须立即返回；ChatCompletions 使用 OpenAI 错误体与 code，不走本函数。
func respondServiceError(c *gin.Context, err error, fallback string) {
	var svcErr *service.Error
	// service.Error 已携带面向客户端的状态码与消息，原样写入统一信封。
	if errors.As(err, &svcErr) {
		response.Error(c, svcErr.Status, svcErr.Message)
		return
	}
	// 未分类错误对外只暴露通用 500 消息，避免泄露内部细节。
	response.Error(c, http.StatusInternalServerError, fallback)
}

// EstimateContext 处理 POST /v1/context/estimate，按指定或当前模型返回无状态上下文估算与构成明细。
func EstimateContext(models *service.ModelService) gin.HandlerFunc {
	return func(c *gin.Context) {
		var input estimateContextRequest
		if !decodeJSONBody(c, maxChatRequestBytes, &input) {
			return
		}
		userID, ok := currentUser(c)
		if !ok {
			return
		}
		result, err := models.EstimateContext(c.Request.Context(), service.ContextEstimateRequest{
			UserID:     userID,
			Model:      input.Model,
			Messages:   input.Messages,
			Tools:      input.Tools,
			ToolChoice: input.ToolChoice,
		})
		if err != nil {
			// 业务错误保留服务层状态码与消息；未分类错误统一返回通用 500。
			respondServiceError(c, err, "context estimation failed")
			return
		}
		response.Success(c, http.StatusOK, result)
	}
}

// UpdateCurrentModel 校验目标仍在目录后保存为当前用户模型；已有运行不受影响。
// 请求体上限为 maxModelRequestBytes；成功返回 200 与规范化后的 current，service.Error 保留其状态码与消息，其余错误返回 500。
func UpdateCurrentModel(models *service.ModelService) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 有大小上限解码切换请求体，失败时 decodeJSONBody 已写出 400 或 413（超限）。
		var input selectModelRequest
		if !decodeJSONBody(c, maxModelRequestBytes, &input) {
			return
		}
		// APIKeyAuth 已写入用户身份；缺失时 currentUser 写出 401。
		userID, ok := currentUser(c)
		if !ok {
			return
		}
		// 只保存后续运行默认模型，不修改目录或已有 Run 的模型绑定。
		current, err := models.UpdateCurrentModel(c.Request.Context(), userID, input.Model)
		if err != nil {
			// 业务错误（目标模型不在目录 400、选择存储不可用 503）保留服务层状态码与消息；
			// 未分类错误统一返回通用 500，不向客户端暴露存储细节。
			respondServiceError(c, err, "model selection failed")
			return
		}
		// 返回规范化后的目标模型 ID，便于客户端确认选择结果。
		response.Success(c, http.StatusOK, modelSelectionResponse{Current: current})
	}
}
