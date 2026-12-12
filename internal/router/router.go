// Package router 将网关各模块的处理器注册到 Gin 引擎。
package router

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// Handlers 通过匿名字段组合业务处理器和中间件，Middleware 必须提供。
type Handlers struct {
	*handler.RelayHandler
	*handler.APIKeyHandler
	*middleware.Middleware
}

// Register 按访问日志、异常恢复的顺序注册全局中间件，再挂载公开与认证路由。
func Register(engine *gin.Engine, handlers Handlers) {
	// 访问日志包住 Recovery，才能记录恢复后的最终状态和流中断标记。
	engine.Use(handlers.HTTPLog, handlers.Recovery)
	engine.NoRoute(func(c *gin.Context) {
		response.Error(c, http.StatusNotFound, "route not found")
	})

	// 公开路由不挂载认证，健康检查无需访问 Redis 或上游。
	engine.GET("/health", handler.Health)
	if handlers.APIKeyHandler != nil {
		engine.GET("/public/api-key", handlers.Get)
		admin := engine.Group("/admin", handlers.AdminAuthMiddleware)
		admin.POST("/api-keys", handlers.Generate)
	}

	// 需要认证的接口统一注册到此组，后续新增接口自动继承认证。
	protected := engine.Group("/v1", handlers.AuthMiddleware)
	if handlers.RelayHandler != nil {
		protected.POST("/chat/completions", response.WithErrorFormat(response.OpenAIErrorBody), handlers.ChatCompletions)
	}
}
