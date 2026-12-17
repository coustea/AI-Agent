// Package router 组装网关的公开、管理和模型路由。
package router

import (
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// New 组装管理接口与模型接口：管理接口使用外部身份系统的无状态 JWT，模型接口使用用户 API Key。
func New(auth *service.AuthService, keys *service.APIKeyService, rateLimit gin.HandlerFunc, gateway *model.Gateway, usage *metering.UsageRecorder, baseLog *zap.Logger) *gin.Engine {
	log := logger.Default(baseLog)
	engine := gin.New()
	engine.HandleMethodNotAllowed = true
	// 客户端 IP 取连接对端地址，忽略不受信任的转发头。
	_ = engine.SetTrustedProxies(nil)

	// 生命周期中间件最先进入、最后收尾，才能记录恢复后的状态并处理任意下游 panic。
	engine.Use(middleware.RequestLifecycle(log))
	// 浏览器预检在认证前结束，实际请求仍由各自路由组校验凭据。
	engine.Use(middleware.CORS())

	engine.NoRoute(func(c *gin.Context) {
		enableOpenAIErrorForV1(c)
		response.Error(c, http.StatusNotFound, "route not found")
	})
	engine.NoMethod(func(c *gin.Context) {
		enableOpenAIErrorForV1(c)
		response.Error(c, http.StatusMethodNotAllowed, "method not allowed")
	})

	apiKeys := handler.NewAPIKeyHandler(keys, log)
	jwtAuth := middleware.JWTAuth(auth.VerifyJWT, log)
	engine.GET("/health", handler.Health)
	engine.POST("/api-keys", jwtAuth, apiKeys.Create)
	engine.GET("/api-keys", jwtAuth, apiKeys.List)
	engine.GET("/api-keys/:id", jwtAuth, apiKeys.Get)
	engine.DELETE("/api-keys/:id", jwtAuth, apiKeys.Delete)

	// OpenAI 错误格式必须包在认证外层，否则认证失败时 set 还没执行，响应会变成
	// 普通管理接口信封。模型请求再单独经过用户维度限流，Token 与 Usage 查询不占额度。
	v1 := engine.Group("/v1")
	v1.Use(response.UseOpenAIErrors, middleware.APIKeyAuth(keys.Validate, log))
	v1.POST("/chat/completions", middleware.CallHeaders(), rateLimit, handler.ChatCompletions(gateway))
	v1.GET("/usage/runs/:run", handler.RunUsage(usage))
	v1.POST("/usage/query", handler.QueryRunUsage(usage))
	v1.POST("/tokenize", handler.Tokenize(gateway, log))
	v1.GET("/models", handler.ListModels(gateway))
	v1.GET("/models/spec", handler.ModelSpec(gateway, log))
	return engine
}

// enableOpenAIErrorForV1 让 /v1 下未匹配路由和错误方法在认证中间件未执行时
// 仍返回与模型接口一致的 OpenAI 错误体；其他路径继续使用管理接口信封。
func enableOpenAIErrorForV1(c *gin.Context) {
	path := c.Request.URL.Path
	if path == "/v1" || strings.HasPrefix(path, "/v1/") {
		response.EnableOpenAIErrors(c)
	}
}
