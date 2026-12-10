package middleware

import (
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// AuthMiddleware 校验 Bearer API Key，失败时终止后续处理器。
func (m *Middleware) AuthMiddleware(c *gin.Context) {
	authorization := c.GetHeader("Authorization")
	if authorization == "" {
		response.Error(c, http.StatusUnauthorized, "Missing Authorization header")
		c.Abort()
		return
	}
	// 解析 apikey
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		response.Error(c, http.StatusUnauthorized, "Invalid Authorization header format")
		c.Abort()
		return
	}
	apiKey := parts[1]
	// 复用签发服务的哈希校验，保持 Redis 存储格式一致。
	valid, err := m.ParseAPIKey(c.Request.Context(), apiKey)
	if err != nil {
		response.Error(c, http.StatusInternalServerError, "Internal Server Error")
		c.Abort()
		return
	}
	if !valid {
		response.Error(c, http.StatusUnauthorized, "Invalid API Key")
		c.Abort()
		return
	}
	// 将认证后的 API Key 存入上下文
	c.Set("api_key", apiKey)
	// 放行请求
	c.Next()
}
