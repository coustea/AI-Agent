// auth.go 分别校验模型调用的共享 Key 和管理接口的独立凭据。
package middleware

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// APIKeyAuth 只接收校验方法，认证过程无需了解签发材料和存储方式。
func APIKeyAuth(validate func(context.Context, string) (bool, error)) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 只在认证阶段解析模型请求的 Bearer 凭据。
		key, ok := bearerToken(c)
		if !ok {
			return
		}
		// 区分认证服务故障和无效凭据，两种情况都在计数前终止请求。
		valid, err := validate(c.Request.Context(), key)
		if err != nil {
			c.Abort()
			response.Error(c, http.StatusInternalServerError, "Internal Server Error")
			return
		}
		if !valid {
			c.Abort()
			response.Error(c, http.StatusUnauthorized, "Invalid API Key")
			return
		}
		c.Next()
	}
}

// AdminAuth 在注册路由时计算管理员凭据摘要，首次签发也无需读取 Redis。
func AdminAuth(adminKey string) gin.HandlerFunc {
	want := sha256.Sum256([]byte(adminKey))
	return func(c *gin.Context) {
		token, ok := bearerToken(c)
		if !ok {
			return
		}
		// 比较固定长度摘要，避免凭据长度影响比较耗时。
		got := sha256.Sum256([]byte(token))
		if subtle.ConstantTimeCompare(want[:], got[:]) != 1 {
			c.Abort()
			response.Error(c, http.StatusUnauthorized, "Invalid administrator credential")
			return
		}
		c.Next()
	}
}

// bearerToken 统一解析 Bearer 请求头，缺失或格式错误时终止请求。
func bearerToken(c *gin.Context) (string, bool) {
	authorization := c.GetHeader("Authorization")
	if authorization == "" {
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Missing Authorization header")
		return "", false
	}
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Invalid Authorization header format")
		return "", false
	}
	return parts[1], true
}
