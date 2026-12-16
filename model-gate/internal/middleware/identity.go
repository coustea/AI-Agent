// identity.go 在 Gin Context 中保存认证后的可信用户身份。
package middleware

import (
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
)

const identityContextKey = "modelgate.identity"
const providerContextKey = "modelgate.provider"

func setIdentity(c *gin.Context, identity service.Identity) {
	c.Set(identityContextKey, identity)
}

// SetProvider 记录按模型路由后实际选择的供应商，供访问日志使用。
func SetProvider(c *gin.Context, provider string) {
	c.Set(providerContextKey, provider)
}

// Provider 读取模型请求实际路由到的供应商，未经过模型路由时返回空字符串。
func Provider(c *gin.Context) string {
	provider, _ := c.Get(providerContextKey)
	name, _ := provider.(string)
	return name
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
