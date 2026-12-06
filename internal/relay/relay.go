package relay

import (
	"fmt"
	"net/http"
	"net/http/httputil"
	"strings"

	"github.com/gin-gonic/gin"

	"github.com/coustea/ModelGate/internal/provider"
)

// Relay 管理所有供应商代理。
type Relay struct {
	providers map[string]*httputil.ReverseProxy
}

// New 初始化所有供应商代理。
func New(
	cfg map[string]provider.Provider,
	transport http.RoundTripper,
) (*Relay, error) {
	if len(cfg) == 0 {
		return nil, fmt.Errorf("no providers configured")
	}

	providers := make(map[string]*httputil.ReverseProxy, len(cfg))

	for name, item := range cfg {
		proxy, err := provider.NewProxy(item, transport)
		if err != nil {
			return nil, fmt.Errorf("provider %s: %w", name, err)
		}

		providers[name] = proxy
	}

	return &Relay{
		providers: providers,
	}, nil
}

// ChatCompletions 根据 X-Provider 选择上游供应商。
func (r *Relay) ChatCompletions(c *gin.Context) {
	name := strings.TrimSpace(c.GetHeader("X-Provider"))

	if name == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"error": gin.H{
				"message": "X-Provider header is required",
				"type":    "invalid_request_error",
			},
		})
		return
	}

	proxy, ok := r.providers[name]
	if !ok {
		c.JSON(http.StatusNotFound, gin.H{
			"error": gin.H{
				"message": "provider not found",
				"type":    "invalid_request_error",
			},
		})
		return
	}

	// 不修改请求体，直接转发。
	proxy.ServeHTTP(c.Writer, c.Request)
}
