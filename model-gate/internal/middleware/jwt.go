// jwt.go 验证管理接口携带的外部身份系统 JWT（无状态 HS256 验签）。
package middleware

import (
	"errors"
	"net/http"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// JWTAuth 验证外部身份系统签发的 Bearer JWT，并把验签得到的身份写入请求上下文。
func JWTAuth(verify func(string) (service.Identity, error), baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		token, ok := bearerToken(c)
		if !ok {
			return
		}
		identity, err := verify(token)
		if err != nil {
			c.Abort()
			switch {
			case errors.Is(err, service.ErrInvalidToken):
				response.Error(c, http.StatusUnauthorized, "Invalid or expired token")
			default:
				log.Error("jwt authentication failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
				response.Error(c, http.StatusInternalServerError, "Internal Server Error")
			}
			return
		}
		setIdentity(c, identity)
		c.Next()
	}
}
