// Package proxy 负责校验上游 URL、改写代理请求、注入供应商认证并处理流式响应和传输错误。
package proxy

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"strings"
	"time"

	"github.com/coustea/ModelGate/internal/apierror"
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"go.uber.org/zap"
)

// BodyObserver wraps an upstream response body so the caller can record whether
// the transport reached a clean EOF or stopped with an error. The proxy does not
// buffer or interpret SSE itself; it only gives the consumer an observation hook.
type BodyObserver interface {
	ObserveBody(io.ReadCloser) io.ReadCloser
}

type bodyObserverKey struct{}

// WithBodyObserver attaches a response-body observation hook to a request
// context. It is used by Model Runtime's response writer without coupling the
// proxy to Usage, tokens or model routing.
func WithBodyObserver(ctx context.Context, observer BodyObserver) context.Context {
	return context.WithValue(ctx, bodyObserverKey{}, observer)
}

// sharedTransport builds one bounded transport shared by all provider proxies.
// ResponseHeaderTimeout bounds a hung upstream before headers; there is no
// overall client timeout because a legitimately long SSE generation may run for
// many minutes and is canceled by the request context instead.
func sharedTransport() *http.Transport {
	transport, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		transport = &http.Transport{Proxy: http.ProxyFromEnvironment}
	} else {
		transport = transport.Clone()
	}
	transport.DialContext = (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	transport.ResponseHeaderTimeout = 5 * time.Minute
	transport.IdleConnTimeout = 90 * time.Second
	transport.MaxIdleConns = 100
	transport.MaxIdleConnsPerHost = 16
	return transport
}

// upstream 保存供应商固定配置，供标准库反向代理的请求和错误回调使用。
type upstream struct {
	target *url.URL
	apiKey string
	log    *zap.Logger
}

// NewHandlers 在启动时校验全部供应商并构建代理表，请求只能选择已配置的目标。
func NewHandlers(providers map[string]config.Provider, baseLog *zap.Logger) (map[string]http.Handler, error) {
	log := logger.Default(baseLog)
	handlers := make(map[string]http.Handler, len(providers))
	transport := sharedTransport()
	for name, cfg := range providers {
		providerLog := log.With(zap.String("provider", name))
		p, err := newProxy(cfg, transport, providerLog)
		if err != nil {
			transport.CloseIdleConnections()
			return nil, fmt.Errorf("provider %s: %w", name, err)
		}
		handlers[name] = p
		providerLog.Info("provider proxy initialized", zap.String("base_url", cfg.BaseURL))
	}
	return handlers, nil
}

// newProxy 为单个供应商构建支持普通 JSON 和 SSE 的反向代理。
func newProxy(cfg config.Provider, transport *http.Transport, log *zap.Logger) (http.Handler, error) {
	// 启动时拼好完整对话接口地址，避免每次请求重复解析供应商配置。
	target, err := chatCompletionsURL(cfg.BaseURL)
	if err != nil {
		return nil, err
	}

	// 代理内部的响应复制错误使用标准库日志接口，此出口沿用带 provider 字段的注入日志器。
	proxyLog, err := zap.NewStdLogAt(log, zap.ErrorLevel)
	if err != nil {
		return nil, fmt.Errorf("configure proxy error log: %w", err)
	}

	p := &upstream{
		target: target,
		apiKey: cfg.APIKey,
		log:    log,
	}
	return &httputil.ReverseProxy{
		ErrorLog: proxyLog,
		// 所有供应商共享有界连接池与响应头超时；SSE 仍由请求 Context 取消。
		Transport: transport,
		// 立即刷新上游数据，让客户端在生成结束前就能收到 SSE 事件。
		FlushInterval: -1,
		// 转发请求只消费一次：POST 请求体不可重放，Transport 不会自动重发以绕过 call_id 幂等。
		Rewrite: p.rewrite,
		// 写回响应前调整网关控制的响应头，状态码和响应体仍由代理透传。
		ModifyResponse: modifyResponse,
		ErrorHandler:   p.errorHandler,
	}, nil
}

// rewrite 改写发往上游的请求目标和请求头，隔离客户端敏感头并注入供应商认证。
// 这里是出站请求头的唯一构造点；调用方只需准备请求体和长度，不应再自行删改上游头。
func (p *upstream) rewrite(r *httputil.ProxyRequest) {
	// 只改写发往上游的请求，客户端原请求仍供访问日志和取消信号传递使用。
	r.SetURL(p.target)
	// SetURL 会拼上网关路由，这里只保留供应商接口路径和客户端查询参数。
	r.Out.URL.Path = p.target.Path
	r.Out.URL.RawPath = p.target.RawPath

	// 重建请求头，避免将客户端的 Authorization 和 Cookie 发给供应商。
	r.Out.Header = make(http.Header)
	r.Out.Header.Set("Content-Type", "application/json")
	r.Out.Header.Set("Accept", "application/json, text/event-stream")
	// 请求体不做解压或重新编码，因此必须保留原有的内容编码说明。
	if encoding := r.In.Header.Get("Content-Encoding"); encoding != "" {
		r.Out.Header.Set("Content-Encoding", encoding)
	}
	// 上游认证只使用服务端保存的密钥，客户端提供的认证头不会被沿用。
	if p.apiKey != "" {
		r.Out.Header.Set("Authorization", "Bearer "+p.apiKey)
	}
}

// modifyResponse 保留网关的请求 ID 和跨域策略，并为 SSE 响应关闭下游代理缓冲。
func modifyResponse(resp *http.Response) error {
	// 记录上游 Body 是否干净读到 EOF，供 Model Runtime 判断流是否真正终结。
	if observer, ok := resp.Request.Context().Value(bodyObserverKey{}).(BodyObserver); ok {
		resp.Body = observer.ObserveBody(resp.Body)
	}
	// 请求 ID 与调用关联 ID 由网关控制，避免上游响应头覆盖客户端回显值。
	resp.Header.Del("X-Request-ID")
	resp.Header.Del("X-Run-ID")
	resp.Header.Del("X-Call-ID")

	// 反向代理会追加上游响应头，重复的 Allow-Origin 会导致浏览器拒绝响应。
	for name := range resp.Header {
		if strings.HasPrefix(name, "Access-Control-") {
			delete(resp.Header, name)
		}
	}

	// 兼容 Content-Type 中的大小写及 charset 参数，仅对 SSE 响应添加关闭缓冲提示。
	contentType := strings.ToLower(resp.Header.Get("Content-Type"))
	if strings.HasPrefix(contentType, "text/event-stream") {
		// 提示下游 Nginx 关闭缓冲，及时传递每个事件。
		resp.Header.Set("X-Accel-Buffering", "no")
	}
	return nil
}

// CloseIdleConnections releases the shared transport's idle upstream sockets when
// the HTTP server is shutting down. Handler values are standard ReverseProxy
// instances created by NewHandlers, so a type assertion is sufficient.
func CloseIdleConnections(handlers map[string]http.Handler) {
	for _, handler := range handlers {
		if reverseProxy, ok := handler.(*httputil.ReverseProxy); ok {
			if transport, ok := reverseProxy.Transport.(*http.Transport); ok {
				transport.CloseIdleConnections()
				return
			}
		}
	}
}

// errorHandler 处理上游传输失败，客户端取消时仅记调试日志，其余情况返回 502。
func (p *upstream) errorHandler(w http.ResponseWriter, r *http.Request, err error) {
	// p.log 已附带 provider 字段，这里显式附带 request_id 与实际访问的上游目标。
	requestLog := p.log.With(
		logger.RequestIDField(r.Context()),
		zap.String("upstream_host", r.URL.Host),
		zap.String("upstream_path", r.URL.Path),
		zap.Error(err),
	)
	if r.Context().Err() != nil {
		// 客户端已取消请求，结束转发，避免将取消记为上游故障。
		requestLog.Debug("client canceled request")
		return
	}
	requestLog.Error("upstream request failed", zap.String("method", r.Method))

	// 此处处理传输错误并返回 502；上游正常返回的 4xx、5xx 不走这个分支。
	body := apierror.OpenAIErrorBody(http.StatusBadGateway, "upstream request failed")
	// 错误体仅包含字符串。
	data, _ := json.Marshal(body)
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusBadGateway)
	_, _ = w.Write(data)
}

// chatCompletionsURL 校验供应商 HTTP(S) 根地址并追加对话接口路径。
// 根地址不得包含完整接口路径、内嵌认证、查询参数或片段。
func chatCompletionsURL(baseURL string) (*url.URL, error) {
	// 先清理配置值的首尾空白，再解析成可逐项校验的 URL。
	target, err := url.Parse(strings.TrimSpace(baseURL))
	if err != nil {
		return nil, fmt.Errorf("parse base_url: %w", err)
	}
	// 必须提供完整的 HTTP(S) 地址，相对路径和其他协议不能作为代理目标。
	if target.Host == "" || (target.Scheme != "http" && target.Scheme != "https") {
		return nil, fmt.Errorf("invalid provider base_url")
	}
	// 根地址只负责定位接口，认证由 APIKey 管理，查询参数由具体请求携带。
	if target.User != nil || target.RawQuery != "" || target.Fragment != "" {
		return nil, fmt.Errorf("base_url must not contain credentials, query or fragment")
	}
	// 保留 /v1、/api/v1 等供应商前缀，但拒绝完整接口路径，避免重复追加。
	basePath := strings.TrimRight(target.Path, "/")
	if strings.HasSuffix(basePath, "/chat/completions") {
		return nil, fmt.Errorf("base_url must not include /chat/completions")
	}

	// 根地址也从 / 开始拼接，保证转发请求的路径以斜杠开头。
	target.Path = path.Join("/", basePath, "chat/completions")
	// 路径已经重新拼接，清除旧的转义路径，让 URL 根据新的 Path 生成编码。
	target.RawPath = ""
	return target, nil
}
