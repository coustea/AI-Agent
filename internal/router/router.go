// Package router 组装网关的公开、管理和模型路由。
package router

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/coustea/ModelGate/internal/token"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// New 组装管理接口与模型接口：管理接口使用 Mentorly JWT，模型接口使用用户 API Key。
func New(auth *service.AuthService, keys *service.APIKeyService, rateLimit gin.HandlerFunc, proxies map[string]http.Handler, tokens *token.Service, usage *service.UsageRecorder, baseLog *zap.Logger) *gin.Engine {
	log := logger.Default(baseLog)
	engine := gin.New()
	// 客户端 IP 取连接对端地址，忽略不受信任的转发头。
	_ = engine.SetTrustedProxies(nil)

	// Logger 最先进入、最后记录，才能拿到 Recovery 处理后的状态和流中断标记。
	engine.Use(middleware.Logger(log))
	engine.Use(middleware.Recovery(log))
	// 浏览器预检在认证前结束，实际请求仍由各自路由组校验凭据。
	engine.Use(middleware.CORS())

	engine.NoRoute(func(c *gin.Context) {
		response.Error(c, http.StatusNotFound, "route not found")
	})

	apiKeys := handler.NewAPIKeyHandler(keys, log)
	jwtAuth := middleware.JWTAuth(auth.VerifyJWT, log)
	engine.GET("/health", handler.Health)
	engine.POST("/api-keys", jwtAuth, apiKeys.Create)
	engine.GET("/api-keys", jwtAuth, apiKeys.List)
	engine.GET("/api-keys/:id", jwtAuth, apiKeys.Get)
	engine.DELETE("/api-keys/:id", jwtAuth, apiKeys.Delete)

	// 先认证再路由。模型请求单独经过用户维度限流，Token 估算与规格查询不占用模型额度。
	v1 := engine.Group("/v1")
	v1.Use(middleware.APIKeyAuth(keys.Validate, log), response.UseOpenAIErrors)
	v1.POST("/chat/completions", rateLimit, handler.ChatCompletions(proxies, tokens, usage, log))
	v1.POST("/tokenize", handler.Tokenize(tokens, log))
	v1.GET("/models/spec", handler.ModelSpec(tokens, log))
	return engine
}
