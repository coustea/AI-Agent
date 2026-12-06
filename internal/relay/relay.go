package relay

import (
	"fmt"
	"net/http"
	"net/http/httputil"
	"strings"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"

	"github.com/coustea/ModelGate/internal/config"
)

type Relay struct {
	proxies map[string]*httputil.ReverseProxy
}

func New(providers map[string]config.Provider) (*Relay, error) {
	// 启动时为每个供应商建立代理，处理请求时只查表。
	proxies := make(map[string]*httputil.ReverseProxy, len(providers))
	for name, cfg := range providers {
		proxy, err := newProxy(name, cfg)
		if err != nil {
			return nil, fmt.Errorf("provider %s: %w", name, err)
		}

		proxies[name] = proxy

		zap.L().Info(
			"provider proxy initialized",
			zap.String("provider", name),
			zap.String("base_url", cfg.BaseURL),
		)
	}

	return &Relay{proxies: proxies}, nil
}

func (r *Relay) ChatCompletions(c *gin.Context) {
	name := strings.TrimSpace(c.GetHeader("X-Provider"))

	if name == "" {
		zap.L().Warn(
			"missing X-Provider header",
			zap.String("client_ip", c.ClientIP()),
		)

		c.JSON(http.StatusBadRequest, gin.H{
			"error": gin.H{
				"message": "X-Provider header is required",
				"type":    "invalid_request_error",
			},
		})
		return
	}

	proxy, ok := r.proxies[name]
	if !ok {
		zap.L().Warn(
			"provider not found",
			zap.String("provider", name),
			zap.String("client_ip", c.ClientIP()),
		)

		c.JSON(http.StatusNotFound, gin.H{
			"error": gin.H{
				"message": "provider not found",
				"type":    "invalid_request_error",
			},
		})
		return
	}

	zap.L().Debug(
		"relay request",
		zap.String("provider", name),
		zap.String("client_ip", c.ClientIP()),
	)

	// 传入原始请求，让客户端断开连接时也能取消上游请求。
	proxy.ServeHTTP(c.Writer, c.Request)
}
