// identity.go 在 Gin Context 中保存认证后的用户身份与供应商信息。
// handler 的处理函数与认证、限流、访问日志中间件共享同一组上下文键。
// 这里只负责单请求上下文值的存取，不验证凭据或判定业务权限；值不跨请求共享，调用方必须检查读取结果。
package middleware

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
)

const (
	identityContextKey = "modelgate.identity"
	providerContextKey = "modelgate.provider"
)

// SetIdentity 把认证通过的用户身份写入当前请求上下文。
// identity 应来自已验证的认证回调且 UserID 非空；本函数不校验内容，也不写响应。
func SetIdentity(c *gin.Context, identity service.Identity) {
	// 身份只写入当前请求的 Gin Context，供认证之后挂载的中间件与 handler 读取，由本文件统一管理键。
	c.Set(identityContextKey, identity)
}

// IdentityFrom 读取认证中间件写入的身份；缺少用户标识时返回 false。
// 返回上下文中的身份值副本；类型不符或 UserID 为空都视为未认证。
// 本函数不写响应、不终止请求，由调用方决定失败处理。
func IdentityFrom(c *gin.Context) (service.Identity, bool) {
	value, ok := c.Get(identityContextKey)
	if !ok {
		// 未挂认证中间件或此前认证失败时键不存在，直接按未认证返回。
		return service.Identity{}, false
	}
	identity, ok := value.(service.Identity)
	// 类型不符或 UserID 为空都按未认证处理，防止不完整身份绕过 RequireIdentity 的保护。
	if !ok || identity.UserID == "" {
		return service.Identity{}, false
	}
	return identity, true
}

// RequireIdentity 返回当前请求的已认证身份；身份缺失或无效时写出 401 并返回 false。
// 本函数不调用 c.Abort()，只返回 false，调用方必须立即返回，避免在未认证状态下继续处理。
func RequireIdentity(c *gin.Context) (service.Identity, bool) {
	identity, ok := IdentityFrom(c)
	if !ok {
		// 写出 401 后返回 false；因未 Abort，调用方必须立刻 return，防止后续逻辑继续访问资源。
		response.Error(c, http.StatusUnauthorized, "authentication required")
		return service.Identity{}, false
	}
	return identity, true
}

// SetProvider 记录按模型路由后实际选择的供应商，供访问日志使用。
// provider 必须来自服务端模型解析结果而非客户端输入，并在访问日志收尾前调用。
func SetProvider(c *gin.Context, provider string) {
	// 写入单请求上下文，由最外层 RequestLifecycle 的访问日志字段通过 ProviderFrom 读取。
	c.Set(providerContextKey, provider)
}

// ProviderFrom 读取模型请求实际路由到的供应商，未经过模型路由时返回空字符串。
// 值缺失、类型不符或为空时均返回空串；仅用于日志标注等非安全用途，不参与权限判断。
func ProviderFrom(c *gin.Context) string {
	provider, _ := c.Get(providerContextKey)
	// 类型断言失败会得到空串，读取失败不影响请求，也不能据此认为请求已经过模型路由。
	name, _ := provider.(string)
	return name
}
