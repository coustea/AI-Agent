package router

import (
	"net/http"

	"github.com/gin-gonic/gin"

	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/relay"
)

func New(r *relay.Relay) *gin.Engine {
	engine := gin.New()
	_ = engine.SetTrustedProxies(nil)
	// 访问日志包住 Recovery，才能记录 panic 恢复后的最终状态码。
	engine.Use(middleware.HTTPLog, middleware.Recovery)

	engine.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "ok"})
	})

	engine.POST("/v1/chat/completions", r.ChatCompletions)

	return engine
}
