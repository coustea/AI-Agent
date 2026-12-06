package router

import (
	"net/http"

	"github.com/gin-gonic/gin"

	"github.com/coustea/ModelGate/internal/relay"
)

func New(r *relay.Relay) *gin.Engine {
	engine := gin.New()

	// 健康检查。
	engine.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{
			"status": "ok",
		})
	})

	// 固定 OpenAI API 地址。
	engine.POST("/v1/chat/completions", r.ChatCompletions)

	return engine
}
