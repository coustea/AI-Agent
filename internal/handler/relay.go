// relay.go 处理对话转发 HTTP 请求，负责解析请求头、映射错误响应并委托 RelayService 执行转发。

package handler

import (
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// RelayHandler 组合对话转发服务与日志器，负责 HTTP 接入与错误响应映射。
type RelayHandler struct {
	*service.RelayService
	log *zap.Logger
}

// NewRelayHandler 创建对话转发处理器。
func NewRelayHandler(relay *service.RelayService, baseLog *zap.Logger) *RelayHandler {
	return &RelayHandler{
		RelayService: relay,
		log:          logger.Default(baseLog),
	}
}

// ChatCompletions 读取 X-Provider 请求头并调用转发服务，缺少或未匹配供应商时返回对应 HTTP 错误。
func (h *RelayHandler) ChatCompletions(c *gin.Context) {
	// 供应商名称只从路由请求头读取，请求体中的 model 等参数保持原样交给上游。
	name := strings.TrimSpace(c.GetHeader("X-Provider"))
	reqID := logger.RequestIDField(c.Request.Context())

	err := h.Forward(c.Writer, c.Request, name)
	if err == nil {
		return
	}

	switch {
	case errors.Is(err, service.ErrProviderRequired):
		h.log.Warn(
			"missing X-Provider header",
			reqID,
			zap.String("client_ip", c.ClientIP()),
		)
		response.Error(c, http.StatusBadRequest, "X-Provider header is required")
	case errors.Is(err, service.ErrProviderNotFound):
		h.log.Warn(
			"provider not found",
			reqID,
			zap.String("provider", name),
			zap.String("client_ip", c.ClientIP()),
		)
		response.Error(c, http.StatusNotFound, "provider not found")
	default:
		h.log.Error(
			"relay request failed",
			reqID,
			zap.String("provider", name),
			zap.String("client_ip", c.ClientIP()),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "internal server error")
	}
}
