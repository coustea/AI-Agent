// relay.go 根据请求头选择启动时构建的供应商代理。
package handler

import (
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// ChatCompletions 按 X-Provider 查表，网关不解析或改写请求体。
func ChatCompletions(proxies map[string]http.Handler, log *zap.Logger) gin.HandlerFunc {
	return func(c *gin.Context) {
		name := strings.TrimSpace(c.GetHeader("X-Provider"))
		reqID := logger.RequestIDField(c.Request.Context())
		if name == "" {
			log.Warn("missing X-Provider header", reqID, zap.String("client_ip", c.ClientIP()))
			response.Error(c, http.StatusBadRequest, "X-Provider header is required")
			return
		}

		upstream, ok := proxies[name]
		if !ok {
			log.Warn("provider not found", reqID, zap.String("provider", name), zap.String("client_ip", c.ClientIP()))
			response.Error(c, http.StatusNotFound, "provider not found")
			return
		}

		log.Debug("relay request", reqID, zap.String("provider", name))
		// 传递原始请求，客户端断开时上游能收到取消信号。
		upstream.ServeHTTP(c.Writer, c.Request)
	}
}
