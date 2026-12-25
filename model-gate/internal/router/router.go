// router.go 组装网关 Gin 引擎与全部 HTTP 路由：管理/查询接口使用 JWT，模型推理与目录接口使用用户 API Key。
// Router 只负责中间件挂载、路由分组与端点绑定；请求处理在 handler，业务逻辑在 service。
package router

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/repository"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// New 组装管理接口与模型接口路由，并返回可直接挂载到 http.Server 的 Gin 引擎。
// auth、keys、usage、models 分别提供 JWT 校验、API Key 校验、用量查询与聊天/模型业务；
// rateLimit 是聊天端点的限流存储，baseLog 可为 nil 并由 logger.Default 归一。
// New 不启动监听、不连接外部依赖也不注册优雅关闭，运行生命周期由调用方管理。
func New(auth *service.AuthService, keys *service.APIKeyService, usage *service.UsageService, models *service.ModelService, rateLimit repository.RateLimitStore, baseLog *zap.Logger) *gin.Engine {
	// 统一日志器，baseLog 为 nil 时回退默认值，保证中间件与处理器可安全记录。
	log := logger.Default(baseLog)
	// 使用不预装默认中间件的引擎，由本函数显式控制中间件与处理器的顺序。
	engine := gin.New()
	// 打开 405 处理，使方法不匹配进入 NoMethod 而不是与未知路径一起落成 404。
	engine.HandleMethodNotAllowed = true
	// 客户端 IP 取连接对端地址，忽略不受信任的转发头。
	_ = engine.SetTrustedProxies(nil)

	// 生命周期中间件最先进入、最后收尾，才能记录恢复后的状态并处理任意下游 panic。
	engine.Use(middleware.RequestLifecycle(log))
	// 浏览器预检在认证前结束，实际请求仍由各自路由组校验凭据。
	engine.Use(middleware.CORS())

	engine.NoRoute(func(c *gin.Context) {
		// 未匹配路径统一输出 404 信封错误，不泄露内部路由表。
		response.Error(c, http.StatusNotFound, "route not found")
	})
	engine.NoMethod(func(c *gin.Context) {
		// 聊天协议端点未匹配方法时仍返回 OpenAI 错误体，其他路径使用普通接口信封。
		if c.Request.URL.Path == "/v1/chat/completions" {
			response.EnableOpenAIErrors(c)
		}
		response.Error(c, http.StatusMethodNotAllowed, "method not allowed")
	})

	// 处理器与认证中间件只构造一次并在路由间复用，避免每个请求重复装配依赖。
	apiKeys := handler.NewAPIKeyHandler(keys, log)
	jwtAuth := middleware.JWTAuth(auth.VerifyJWT, log)
	// 健康探针不挂任何认证或限流中间件，供负载均衡与存活探测直接访问。
	engine.GET("/health", handler.Health)
	// API Key 管理接口整体挂 JWT 认证；路径 id 的归属由服务层按 JWT 用户范围校验。
	keysGroup := engine.Group("/api-keys", jwtAuth)
	// 创建返回一次性明文，归属用户取自 JWT 身份。
	keysGroup.POST("", apiKeys.Create)
	// 默认 Key 接口不接收请求体，服务层事务内幂等复用或重新签发。
	keysGroup.POST("/default", apiKeys.CreateDefault)
	// 重命名接口只读取 name 字段，不能修改有效期、状态或归属。
	keysGroup.PATCH("/:id/name", apiKeys.Update)
	keysGroup.GET("", apiKeys.List)
	keysGroup.GET("/:id", apiKeys.Get)
	// 撤销只把状态置为 revoked 并保留记录，重复撤销保持幂等。
	keysGroup.DELETE("/:id", apiKeys.Delete)

	// 普通 JSON 接口使用统一 {code,message,data} 信封；只有聊天协议端点启用 OpenAI 错误体。
	// 推理与目录走用户 API Key，管理/Usage 查询走用户 JWT。
	v1 := engine.Group("/v1")
	// API Key 鉴权中间件按用户 Key 解析身份，并写入 UserID 与 APIKeyID 供处理器读取。
	apiKeyAuth := middleware.APIKeyAuth(keys.Validate, log)
	// 中间件顺序敏感：先启用 OpenAI 错误体，再鉴权、校验并回显调用关联头、限流，最后进入处理器；
	// 前面任一环节失败都按 OpenAI 错误体写出；处理器解析请求并调用 ModelService，由 service 负责流式响应与用量登记。
	v1.POST("/chat/completions",
		response.UseOpenAIErrors,
		apiKeyAuth,
		middleware.CallHeaders(),
		middleware.RateLimit(rateLimit, log),
		handler.ChatCompletions(models),
	)
	// 目录查询、上下文估算与当前模型切换只做 API Key 鉴权，不参与聊天调用的限流与调用头回显。
	v1APIKey := v1.Group("", apiKeyAuth)
	v1APIKey.GET("/models", handler.ListModels(models))
	v1APIKey.POST("/models/select", handler.UpdateCurrentModel(models))
	v1APIKey.POST("/context/estimate", handler.EstimateContext(models))
	// Usage 查询改用 JWT 认证，按 JWT 用户的全部 Key 聚合；接口不接受外部 user_id 参数。
	v1Usage := v1.Group("/usage", jwtAuth)
	v1Usage.GET("/runs/:run", handler.RunUsage(usage))
	v1Usage.POST("/query", handler.QueryRunUsage(usage))
	return engine
}
