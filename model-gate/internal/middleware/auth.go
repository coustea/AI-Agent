// auth.go 校验管理/查询接口的 JWT 与模型推理、目录及选择接口的 API Key，并把认证身份写入请求上下文。
// 认证层只解析凭据并把可信身份写入上下文，不判断具体路由权限；凭据有效性、撤销/过期与账号状态
// 由调用方注入的 service 验证回调负责。
package middleware

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// bearerToken 统一解析 Bearer 请求头，缺失或格式错误时终止请求。
// 仅接受 Authorization 头中恰好两段空白分隔字段且 scheme 为 Bearer（不区分大小写）的凭据；
// 失败时已 Abort 并写出 401，返回 false，调用方必须立即返回；本函数只做格式解析，不验证凭据有效性。
func bearerToken(c *gin.Context) (string, bool) {
	// 只信任标准 Authorization 头，不读取查询参数或 Cookie，避免凭据进入 URL 日志或依赖环境自动携带的凭据。
	authorization := c.GetHeader("Authorization")
	if authorization == "" {
		// 缺失头在入口直接 Abort 并拒绝，防止请求继续进入受限 handler。
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Missing Authorization header")
		return "", false
	}
	// Fields 会折叠空白，要求恰好两段且 scheme 忽略大小写匹配 Bearer，拒绝 Basic 等其他认证格式和空 token。
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Invalid Authorization header format")
		return "", false
	}
	return parts[1], true
}

// authenticate 统一两种 Bearer 凭据的解析、验证、身份写入与失败映射；
// invalid 仅代表可预期的凭据无效错误，其余验证错误按内部故障记录并返回 500。
// validate 由 service 注入，负责凭据有效性、撤销/过期或账号启用状态；本函数不执行业务权限判断。
// 成功时把 Identity 写入 Gin 上下文并继续后续处理器，失败时已终止请求；baseLog 可为 nil，默认回退静默日志。
func authenticate(
	validate func(context.Context, string) (service.Identity, error),
	invalid error,
	invalidMessage, logMessage string,
	baseLog *zap.Logger,
) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		// bearerToken 在失败分支内部已经 Abort 并写出 401，这里直接返回即可。
		token, ok := bearerToken(c)
		if !ok {
			return
		}
		// 将原始 Bearer 凭据交给注入的验证回调；回调负责签名/哈希、有效期、撤销或账号启用等校验及必要的存储访问。
		identity, err := validate(c.Request.Context(), token)
		if err != nil {
			// 先 Abort 阻断 Gin 中间件链，再写错误响应；仅 return 不足以阻止同链后续 handler 执行。
			c.Abort()
			if errors.Is(err, invalid) {
				// 用 errors.Is 匹配哨兵错误，允许回调包装上下文；对外只给固定无效文案，不记录细节或令牌。
				response.Error(c, http.StatusUnauthorized, invalidMessage)
				return
			}
			// 非预期错误可能是数据库等内部故障，带请求 ID 记录便于排查，但对外统一 500 不泄漏原因。
			log.Error(logMessage, logger.RequestIDField(c.Request.Context()), zap.Error(err))
			response.Error(c, http.StatusInternalServerError, "Internal Server Error")
			return
		}
		// 验证成功后才把可信身份写入上下文，供后续限流、计量和 handler 读取。
		SetIdentity(c, identity)
		// 显式调用 c.Next 让后续中间件与 handler 在身份就绪后执行。
		c.Next()
	}
}

// APIKeyAuth 校验 Bearer API Key，成功后把用户身份写入请求上下文；用于推理与模型目录及选择接口。
// validate 负责 Key 状态与有效期；service.ErrInvalidAPIKey 映射为 401，其余验证错误映射为 500，
// 成功身份携带 UserID 和非零 APIKeyID 供限流与用量记录使用。
func APIKeyAuth(validate func(context.Context, string) (service.Identity, error), baseLog *zap.Logger) gin.HandlerFunc {
	// 固定外部文案不暴露 Key 是否存在或过期等细节；错误分类与日志由 authenticate 统一处理。
	return authenticate(validate, service.ErrInvalidAPIKey, "Invalid API Key", "api key authentication failed", baseLog)
}

// JWTAuth 校验外部身份系统签发的 JWT，成功后写入用户身份上下文；用于管理与 Usage 查询接口。
// verify 负责签名、声明与账号启用校验；service.ErrInvalidToken 映射为 401，账号查询等内部故障映射为 500，
// 成功身份只携带 JWT sub 对应的 UserID（APIKeyID 为 0）。
func JWTAuth(verify func(context.Context, string) (service.Identity, error), baseLog *zap.Logger) gin.HandlerFunc {
	// 固定外部文案不区分过期、签名错误或账号停用；错误分类与日志由 authenticate 统一处理。
	return authenticate(verify, service.ErrInvalidToken, "Invalid or expired token", "jwt authentication failed", baseLog)
}
