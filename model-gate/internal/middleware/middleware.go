// middleware.go 统一管理请求 ID、CORS、调用关联头、异常恢复与访问日志。
// 项目内中间件依赖共享 response/logger 包、同包上下文辅助、service.Identity/错误哨兵与 repository.RateLimitStore 接口，不接触具体 handler 或仓储实现。
package middleware

import (
	"crypto/rand"
	"net/http"
	"time"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-contrib/cors"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// maxCallHeaderRunes 与 usage_records.run_id/call_id 的 varchar(64) 对齐，
// 超长值若放行会在登记 Pending 时才失败，因此必须在入口拒绝。
const maxCallHeaderRunes = 64

// RequestLifecycle 生成请求 ID 并记录最终访问日志，同时捕获普通 panic、保留流中断语义。
// 它必须注册为最外层中间件：只有包住后续全部处理器，defer 才能看到最终状态并处理任意 panic。
// log 必须非 nil（装配入口经 logger.Default 归一），否则 panic 恢复和访问日志路径会触发空指针。
// 本中间件只负责请求观测、panic 恢复与错误体兜底，不做认证或业务路由。
func RequestLifecycle(log *zap.Logger) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 计时从最外层入口开始，覆盖后续全部中间件和 handler，收尾时统一写入 latency。
		start := time.Now()

		// 由网关生成请求 ID，客户端可用响应头中的 ID 查找对应日志。
		// 不接受客户端自报 ID，避免外部值伪造日志关联或覆盖网关响应头。
		id := rand.Text()
		c.Header("X-Request-ID", id)

		// 让下游日志共享请求 ID，同时保留原请求的取消信号和截止时间。
		// 使用原 Request.Context 派生而非 context.Background，确保客户端断开能传播到上游代理。
		ctx := logger.WithRequestID(c.Request.Context(), id)
		c.Request = c.Request.WithContext(ctx)

		// 中断标记只在本中间件的收尾逻辑中维护，不依赖跨中间件的 Context 键。
		// 初始为 false；ErrAbortHandler 或已写出响应后的 panic 会置 true，用于访问日志区分完整与截断响应。
		interrupted := false
		defer func() {
			rec := recover()
			// ErrAbortHandler 是 net/http 约定的主动中止信号，必须先于普通 panic 处理，不能写错误体或记录为故障。
			if rec == http.ErrAbortHandler {
				// 交还给 net/http 中止连接或 HTTP/2 流，避免截断的 SSE 被当作正常结束。
				c.Abort()
				interrupted = true
				logRequest(c, log, start, interrupted)
				// 原样重新抛出 sentinel，让 net/http 识别中止并关闭连接/流，而不是当作普通已恢复 panic。
				panic(rec)
			}
			if rec != nil {
				// 停止后续处理器，避免恢复后继续执行同一路由上的业务逻辑。
				c.Abort()

				// 异常详情和堆栈只写入服务端日志，用请求 ID 关联访问日志。
				log.Error("panic recovered",
					logger.RequestIDField(c.Request.Context()),
					zap.Any("panic", rec),
					zap.Stack("stack"),
					zap.String("method", c.Request.Method),
					zap.String("path", c.Request.URL.Path),
					zap.String("client_ip", c.ClientIP()),
				)

				if c.Writer.Written() {
					// 已经写出部分响应时，追加错误 JSON 会破坏原有内容。
					// 标记为中断响应，不尝试补写错误体，由访问日志记录 response_interrupted。
					interrupted = true
				} else {
					// 由当前路由协议决定返回普通接口信封还是 OpenAI 错误体。
					response.Error(c, http.StatusInternalServerError, "internal server error")
				}
			}
			// 正常返回或普通 panic 恢复后统一写访问日志；ErrAbortHandler 分支已在重新 panic 前记录过。
			logRequest(c, log, start, interrupted)
		}()
		c.Next()
	}
}

// logRequest 只记录请求路径和必要字段，避免将查询参数或认证头写入访问日志。
// 路径取 URL.Path 而非带查询串的 URI；身份与供应商字段来自同包上下文辅助，未认证时省略身份字段，未路由时 provider 记录空字符串。
func logRequest(c *gin.Context, log *zap.Logger, start time.Time, interrupted bool) {
	// 固定结构化字段集合便于检索，request_id 与错误日志共享；路径只取 URL.Path，查询参数和认证头不会进入日志。
	fields := []zap.Field{
		logger.RequestIDField(c.Request.Context()),
		zap.String("method", c.Request.Method),
		zap.String("path", c.Request.URL.Path),
		zap.Int("status", c.Writer.Status()),
		zap.Duration("latency", time.Since(start)),
		zap.String("client_ip", c.ClientIP()),
		zap.String("provider", ProviderFrom(c)),
		zap.Bool("response_interrupted", interrupted),
	}
	// IdentityFrom 会过滤空身份；APIKeyID 只对 API Key 鉴权为正，JWT 请求不记录无意义的零值。
	if identity, ok := IdentityFrom(c); ok {
		fields = append(fields, zap.String("user_id", identity.UserID))
		if identity.APIKeyID > 0 {
			fields = append(fields, zap.Int64("api_key_id", identity.APIKeyID))
		}
	}
	// 正常返回与 panic 恢复路径都通过同一条 Info 日志输出最终状态，延迟由最外层入口开始计算。
	log.Info("http request", fields...)
}

// CORS 允许任意来源的前端使用 Bearer 凭据，不启用跨域 Cookie。
// 作为外层中间件，预检请求会直接结束而不进入认证；实际请求仍由各自 JWT 或 API Key 中间件校验。
func CORS() gin.HandlerFunc {
	cfg := cors.DefaultConfig()
	// 所有来源均可调用，但未启用 AllowCredentials，浏览器不会跨域自动携带 Cookie；认证依赖显式 Bearer 头。
	cfg.AllowAllOrigins = true
	// 显式限定允许的方法集合，覆盖管理接口所需的 PATCH/DELETE 及 OPTIONS 预检，不开放其他方法。
	cfg.AllowMethods = []string{http.MethodGet, http.MethodPost, http.MethodPatch, http.MethodDelete, http.MethodOptions}

	// 默认已允许 Content-Type，额外放行网关认证、调用关联与计量控制所需的请求头。
	cfg.AddAllowHeaders("Authorization", "X-Run-ID", "X-Call-ID", "X-Usage-Mode")

	// 允许浏览器读取请求 ID、限流后的重试时间、调用关联 ID 回显与上下文事实。
	cfg.ExposeHeaders = []string{"X-Request-ID", "Retry-After", "X-Run-ID", "X-Call-ID", "X-ModelGate-Context"}
	return cors.New(cfg)
}

// CallHeaders 在模型请求进入限流前校验并回显 X-Run-ID 与 X-Call-ID，
// 供调用方关联日志；超过存储列上限或非法 UTF-8 的关联头直接 400，绝不回显。
// 校验失败时先写 400 再 Abort，非法值不会进入限流、计量或上游调用；空值合法但不回显。
// 合法非空值原样写入响应头，不做 trim 或其他规范化，调用方可用不透明字符串关联日志。
func CallHeaders() gin.HandlerFunc {
	return func(c *gin.Context) {
		runID, callID := c.GetHeader("X-Run-ID"), c.GetHeader("X-Call-ID")
		// Run ID 与 Call ID 都受数据库列宽和 UTF-8 约束；必须在限流前拒绝非法值，避免污染计数或到登记 Pending 时才失败。
		if !validCallHeader(runID) {
			response.Error(c, http.StatusBadRequest, "X-Run-ID must be at most 64 UTF-8 characters")
			// 写响应后立即 Abort，仅 return 不足以阻止 Gin 继续执行同链的限流与 handler。
			c.Abort()
			return
		}
		// Call ID 独立按同一规则校验，任一非法即拒绝整个请求，不能沿用 Run ID 的校验结果。
		if !validCallHeader(callID) {
			response.Error(c, http.StatusBadRequest, "X-Call-ID must be at most 64 UTF-8 characters")
			c.Abort()
			return
		}
		// 合法非空值原样回显供调用方对账；空值不设置响应头，代理 ModifyResponse 会丢弃上游同名头避免覆盖。
		if runID != "" {
			c.Header("X-Run-ID", runID)
		}
		if callID != "" {
			c.Header("X-Call-ID", callID)
		}
		// 两个头均合法后放行；非法请求已在 Abort 后提前返回，绝不会触达限流或上游。
		c.Next()
	}
}

// validCallHeader 允许空值、任意可存 UTF-8 字符与不超过 64 个字符的输入；
// 不限制业务字符集，调用方仍可使用不透明字符串。
func validCallHeader(value string) bool {
	// 按 rune 计数而非字节数，与 varchar(64) 的字符宽度一致，避免多字节 UTF-8 被误拒或截断；空串合法。
	return utf8.ValidString(value) && utf8.RuneCountInString(value) <= maxCallHeaderRunes
}
