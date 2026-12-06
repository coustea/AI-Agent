// Package relay 根据供应商配置构建代理，并按请求头将对话请求转发到对应上游。
package relay

import (
	"fmt"
	"net/http"
	"net/http/httputil"
	"strings"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
)

type Relay struct {
	proxies map[string]*httputil.ReverseProxy
}

// New 为每个供应商预先构建可复用的反向代理，任一供应商配置无效时返回错误。
func New(providers map[string]config.Provider) (*Relay, error) {
	// 启动时为每个供应商建立代理，处理请求时只查表。
	proxies := make(map[string]*httputil.ReverseProxy, len(providers))
	for name, cfg := range providers {
		// 构建时验证并固定上游目标，运行阶段不会根据客户端输入动态创建代理。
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

// ChatCompletions 根据 X-Provider 选择代理，缺少或未匹配供应商时返回请求错误。
// 匹配成功后转发原始请求，保留请求体内容和取消信号。
func (r *Relay) ChatCompletions(c *gin.Context) {
	// 供应商名称只从路由请求头读取，请求体中的 model 等参数保持原样交给上游。
	name := strings.TrimSpace(c.GetHeader("X-Provider"))
	requestLog := logger.FromContext(c.Request.Context())

	// 缺少路由依据属于请求格式错误，直接返回 400，不向上游发起请求。
	if name == "" {
		requestLog.Warn(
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

	// 只允许访问启动时配置过的供应商，未匹配名称返回 404。
	proxy, ok := r.proxies[name]
	if !ok {
		requestLog.Warn(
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

	requestLog.Debug(
		"relay request",
		zap.String("provider", name),
		zap.String("client_ip", c.ClientIP()),
	)

	// 传入原始请求，让客户端断开连接时也能取消上游请求。
	proxy.ServeHTTP(c.Writer, c.Request)
}
