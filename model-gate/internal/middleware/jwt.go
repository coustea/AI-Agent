// jwt.go 验证管理接口携带的 Mentorly JWT。
package middleware

import (
	"context"
	"errors"
	"net/http"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// JWTAuth 验证 Mentorly 签发的 Bearer JWT，并绑定数据库中的可信用户身份。
func JWTAuth(verify func(context.Context, string) (service.Identity, error), baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		token, ok := bearerToken(c)
		if !ok {
			return
		}
		identity, err := verify(c.Request.Context(), token)
		if err != nil {
			c.Abort()
			switch {
			case errors.Is(err, service.ErrInvalidToken):
				response.Error(c, http.StatusUnauthorized, "Invalid or expired token")
			case errors.Is(err, service.ErrUserDisabled):
				response.Error(c, http.StatusForbidden, "User is disabled")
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
