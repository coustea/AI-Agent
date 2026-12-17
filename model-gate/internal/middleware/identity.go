// identity.go 在 Gin Context 中保存认证后的可信用户身份。
package middleware

import (
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
)

const identityContextKey = "modelgate.identity"

func setIdentity(c *gin.Context, identity service.Identity) {
	c.Set(identityContextKey, identity)
}

// Identity 读取认证中间件写入的用户身份，缺失或用户 ID 为空时返回 false。
func Identity(c *gin.Context) (service.Identity, bool) {
	value, ok := c.Get(identityContextKey)
	if !ok {
		return service.Identity{}, false
	}
	identity, ok := value.(service.Identity)
	if !ok || identity.UserID == "" {
		return service.Identity{}, false
	}
	return identity, true
}
