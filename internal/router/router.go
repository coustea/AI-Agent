// Package router 注册网关中间件、健康检查及统一的对话转发入口。
package router

import (
	"net/http"

	"github.com/gin-gonic/gin"

	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/relay"
)

// New 创建 Gin 引擎，配置代理信任策略，并按执行顺序注册日志和恢复中间件。
// 返回的引擎提供健康检查及由 Relay 处理的对话接口。
func New(r *relay.Relay) *gin.Engine {
	// 从空引擎开始注册自己的日志和恢复中间件，避免与 Gin 默认中间件重复执行。
	engine := gin.New()
	// 不信任客户端提交的代理 IP 请求头，ClientIP 直接取当前网络连接的对端地址。
	_ = engine.SetTrustedProxies(nil)
	// 访问日志包住 Recovery，才能记录 panic 恢复后的最终状态码。
	engine.Use(middleware.HTTPLog, middleware.Recovery)

	// 健康检查只确认网关可处理请求，不在每次探测时访问 Redis 或供应商。
	engine.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "ok"})
	})

	// 所有供应商共用一个入口，由 Relay 依据 X-Provider 选择转发目标。
	engine.POST("/v1/chat/completions", r.ChatCompletions)

	return engine
}
