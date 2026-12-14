// Package router 组装网关的公开、管理和模型路由。
package router

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// New 组装密钥服务、模型限流和供应商代理，路由层不直接操作 Redis。
func New(keys *service.APIKeyService, adminKey string, rateLimit gin.HandlerFunc, proxies map[string]http.Handler, baseLog *zap.Logger) *gin.Engine {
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
	engine.GET("/health", handler.Health)
	engine.GET("/public/api-key", apiKeys.Get)

	admin := engine.Group("/admin", middleware.AdminAuth(adminKey))
	admin.POST("/api-keys", apiKeys.Generate)

	// 先认证再限流。只有认证通过的模型请求才消耗额度并使用 OpenAI 错误格式。
	v1 := engine.Group("/v1")
	v1.Use(middleware.APIKeyAuth(keys.Validate), response.UseOpenAIErrors, rateLimit)
	v1.POST("/chat/completions", handler.ChatCompletions(proxies, log))
	return engine
}
