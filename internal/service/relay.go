// relay.go 管理供应商反向代理表，提供与 Web 框架解耦的对话转发服务。

package service

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
)

var (
	// ErrProviderRequired 表示调用方未提供有效的供应商名称。
	ErrProviderRequired = errors.New("X-Provider header is required")
	// ErrProviderNotFound 表示请求的供应商未在启动配置中注册。
	ErrProviderNotFound = errors.New("provider not found")
)

// RelayService 维护启动阶段构建的供应商代理表，并负责按供应商名称转发请求。
type RelayService struct {
	proxies map[string]http.Handler
	log     *zap.Logger
}

// NewRelayService 为每个供应商预先构建可复用的反向代理，任一供应商配置无效时返回错误。
func NewRelayService(providers map[string]config.Provider, baseLog *zap.Logger) (*RelayService, error) {
	log := logger.Default(baseLog)
	// 启动时为每个供应商建立代理，处理请求时只查表。
	proxies := make(map[string]http.Handler, len(providers))
	for name, cfg := range providers {
		// 构建时验证并固定上游目标，运行阶段不会根据客户端输入动态创建代理。
		p, err := proxy.New(name, cfg, log)
		if err != nil {
			return nil, fmt.Errorf("provider %s: %w", name, err)
		}

		proxies[name] = p

		log.Info(
			"provider proxy initialized",
			zap.String("provider", name),
			zap.String("base_url", cfg.BaseURL),
		)
	}

	return &RelayService{
		proxies: proxies,
		log:     log,
	}, nil
}

// Forward 按供应商名称查找代理并转发原始 HTTP 请求，保留请求体与取消信号。
// 缺少或未匹配供应商时返回业务哨兵错误，交由 Handler 层映射 HTTP 状态码。
func (s *RelayService) Forward(w http.ResponseWriter, r *http.Request, providerName string) error {
	name := strings.TrimSpace(providerName)
	if name == "" {
		return ErrProviderRequired
	}

	p, ok := s.proxies[name]
	if !ok {
		return ErrProviderNotFound
	}

	s.log.Debug(
		"relay request",
		logger.RequestIDField(r.Context()),
		zap.String("provider", name),
	)

	// 传入原始请求，让客户端断开连接时也能取消上游请求。
	p.ServeHTTP(w, r)
	return nil
}
