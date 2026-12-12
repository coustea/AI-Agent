// auth.go 分别校验模型调用的共享 Key 与管理接口的独立凭据。
package middleware

import (
	"crypto/sha256"
	"crypto/subtle"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// AuthMiddleware 校验 Bearer API Key，失败时终止后续处理器。
func (m *Middleware) AuthMiddleware(c *gin.Context) {
	apiKey, ok := bearerToken(c)
	if !ok {
		return
	}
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
	// 将认证后的 API Key 存入上下文。
	c.Set("api_key", apiKey)
	c.Next()
}

// AdminAuthMiddleware 只校验独立的管理员凭据，不依赖当前共享 Key 或 Redis。
func (m *Middleware) AdminAuthMiddleware(c *gin.Context) {
	token, ok := bearerToken(c)
	if !ok {
		return
	}
	// 比较固定长度摘要，避免管理员凭据长度影响比较耗时。
	want := sha256.Sum256([]byte(m.adminKey))
	got := sha256.Sum256([]byte(token))
	if m.adminKey == "" || subtle.ConstantTimeCompare(want[:], got[:]) != 1 {
		response.Error(c, http.StatusUnauthorized, "Invalid administrator credential")
		c.Abort()
		return
	}
	c.Next()
}

// bearerToken 统一解析两类认证的 Bearer 请求头，失败时终止处理。
func bearerToken(c *gin.Context) (string, bool) {
	authorization := c.GetHeader("Authorization")
	if authorization == "" {
		response.Error(c, http.StatusUnauthorized, "Missing Authorization header")
		c.Abort()
		return "", false
	}
	// 解析 apikey
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		response.Error(c, http.StatusUnauthorized, "Invalid Authorization header format")
		c.Abort()
		return "", false
	}
	return parts[1], true
}
