// Package proxy 为单个上游厂商构建基于 httputil.ReverseProxy 的反向代理。
// 它按白名单重建出站请求头、注入厂商认证与可选会话头，并统一处理流式响应、传输失败与非 2xx 错误体；
// 不解析模型参数、不缓冲 SSE、也不记录 Usage。请求体由 provider 包预先编译后交给代理转发。
package proxy

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"strconv"
	"strings"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"go.uber.org/zap"
)

// maxUpstreamErrorBytes 限制读取上游错误正文的大小，避免异常上游用超大响应耗尽网关内存。
const maxUpstreamErrorBytes = 64 << 10

// upstreamUserAgent 标识真实调用产品，避免向上游暴露通用 HTTP 库客户端名称。
const upstreamUserAgent = "Mentorly/1.0"

// Config 描述单个厂商反向代理所需的连接、认证与可选会话头配置。
type Config struct {
	Provider      string
	BaseURL       string
	APIKey        string
	SessionHeader string
}

// BodyObserver 包装上游响应体，让调用方记录传输是干净 EOF 还是出错终止。
// 代理自身不缓冲也不解析 SSE，只向消费方提供观察钩子。
// 实现不得缓冲整段响应或改变数据内容，并须转发 Close 释放上游连接。
type BodyObserver func(io.ReadCloser) io.ReadCloser

type bodyObserverKey struct{}

// WithBodyObserver 把响应体观察钩子挂到请求上下文，供计量响应写出器观察传输是否完整结束。
// observer 应非 nil；返回派生 Context，不修改原 Context。
func WithBodyObserver(ctx context.Context, observer BodyObserver) context.Context {
	return context.WithValue(ctx, bodyObserverKey{}, observer)
}

// SharedTransport 为所有厂商代理构建一个共享的有界传输层。
// ResponseHeaderTimeout 限定上游返回响应头前的等待；不设整体客户端超时，
// 因为合法的长 SSE 可能持续数分钟，由请求上下文负责取消。
// 返回的 Transport 可由多个厂商代理共享，关闭时调用 CloseIdleConnections 统一释放空闲连接。
func SharedTransport() *http.Transport {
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

// upstream 保存供应商固定配置，供标准库反向代理的请求改写与错误回调使用。
type upstream struct {
	target        *url.URL
	apiKey        string
	sessionHeader string
	log           *zap.Logger
}

// NewProxy 为单个厂商构建支持普通 JSON 与 SSE 流的反向代理。
// BaseURL 必须是带 Host 的 http/https 地址，聊天端点固定追加 /chat/completions；
// transport 必须由调用方提供并在所有代理间共享，缺失时直接报错而不是另建连接池；
// baseLog 为 nil 时回退静默日志。
func NewProxy(cfg Config, transport *http.Transport, baseLog *zap.Logger) (http.Handler, error) {
	if transport == nil {
		// 缺少共享传输层会让每个代理隐式另建连接池，与启动期统一关闭的生命周期约定冲突。
		return nil, fmt.Errorf("transport is required")
	}
	log := logger.Default(baseLog)
	if provider := strings.TrimSpace(cfg.Provider); provider != "" {
		log = log.With(zap.String("provider", provider))
	}

	target, err := url.Parse(strings.TrimSpace(cfg.BaseURL))
	if err != nil {
		return nil, fmt.Errorf("parse base_url: %w", err)
	}
	if (target.Scheme != "http" && target.Scheme != "https") || target.Host == "" {
		return nil, fmt.Errorf("invalid provider base_url")
	}
	// base_url 约定以版本段结尾（如 /v1），聊天端点固定追加 chat/completions。
	target.Path = path.Join("/", target.Path, "chat/completions")
	target.RawPath = ""

	proxyLog, err := zap.NewStdLogAt(log, zap.ErrorLevel)
	if err != nil {
		return nil, fmt.Errorf("configure proxy error log: %w", err)
	}

	p := &upstream{
		target:        target,
		apiKey:        cfg.APIKey,
		sessionHeader: strings.TrimSpace(cfg.SessionHeader),
		log:           log,
	}
	handler := &httputil.ReverseProxy{
		ErrorLog:       proxyLog,
		Transport:      transport,
		FlushInterval:  -1,
		Rewrite:        p.rewrite,
		ModifyResponse: modifyResponse,
		ErrorHandler:   p.errorHandler,
	}
	// 启动日志只记录厂商、base_url 与固定路径，不输出 API Key 或会话头值。
	log.Info("provider proxy initialized", zap.String("base_url", strings.TrimSpace(cfg.BaseURL)), zap.String("chat_path", "chat/completions"))
	return handler, nil
}

// rewrite 清空入站请求头并按白名单重建发往上游的请求：只保留网关确定的 Content-Type、Accept、User-Agent、
// 可选会话头与厂商 Authorization，客户端头（含用户 API Key、Cookie、转发头）一律不向上游传递。
func (p *upstream) rewrite(r *httputil.ProxyRequest) {
	r.SetURL(p.target)
	r.Out.URL.Path = p.target.Path
	r.Out.URL.RawPath = p.target.RawPath

	// 新建头表而不是复制入站头：透传未知头会泄露用户凭据与客户端元数据。
	r.Out.Header = make(http.Header)
	// ReverseProxy 收尾会补回入站 Trailer 或 chunked 元数据，显式清空避免它们越过请求头白名单。
	r.Out.TransferEncoding = nil
	r.Out.Trailer = nil
	r.Out.Header.Set("Content-Type", "application/json")
	r.Out.Header.Set("Accept", "application/json, text/event-stream")
	r.Out.Header.Set("User-Agent", upstreamUserAgent)
	if p.sessionHeader != "" {
		sessionID := r.In.Header.Get("X-Run-ID")
		if sessionID == "" {
			// 无 Run ID 时生成随机会话 ID，让上游仍能把同一请求的流式分片归为同一会话。
			random := make([]byte, 16)
			_, _ = rand.Read(random)
			sessionID = hex.EncodeToString(random)
		}
		r.Out.Header.Set(p.sessionHeader, sessionID)
	}
	if p.apiKey != "" {
		// 上游认证只使用 provider.json 中的厂商 Key；空 Key 用于本地无鉴权端点。
		r.Out.Header.Set("Authorization", "Bearer "+p.apiKey)
	}
}

// modifyResponse 清理上游回显的网关关联头与 CORS 头，为 SSE 响应关闭下游代理缓冲，
// 并把上游非 2xx 错误归一化为网关统一错误体。
func modifyResponse(resp *http.Response) error {
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		normalizeUpstreamError(resp)
	}
	if observer, ok := resp.Request.Context().Value(bodyObserverKey{}).(BodyObserver); ok {
		resp.Body = observer(resp.Body)
	}
	// 关联 ID 由网关按客户端请求生成，删除上游回显避免覆盖真实的 Run/Call 关联。
	resp.Header.Del("X-Request-ID")
	resp.Header.Del("X-Run-ID")
	resp.Header.Del("X-Call-ID")

	for name := range resp.Header {
		if strings.HasPrefix(name, "Access-Control-") {
			delete(resp.Header, name)
		}
	}

	contentType := strings.ToLower(resp.Header.Get("Content-Type"))
	if strings.HasPrefix(contentType, "text/event-stream") {
		// 提示反向代理层不要缓冲 SSE，配合 FlushInterval=-1 保证事件逐块到达客户端。
		resp.Header.Set("X-Accel-Buffering", "no")
	}
	return nil
}

// errorHandler 处理上游传输失败：请求 Context 已结束时只记调试日志（客户端已断开，无需再写响应），
// 其余情况记错误日志并返回统一 502 错误体。
func (p *upstream) errorHandler(w http.ResponseWriter, r *http.Request, err error) {
	requestLog := p.log.With(
		logger.RequestIDField(r.Context()),
		zap.String("upstream_host", r.URL.Host),
		zap.String("upstream_path", r.URL.Path),
		zap.Error(err),
	)
	if r.Context().Err() != nil {
		requestLog.Debug("client canceled request")
		return
	}
	requestLog.Error("upstream request failed", zap.String("method", r.Method))
	response.OpenAIError(w, http.StatusBadGateway, "upstream request failed", "")
}

// normalizeUpstreamError 将有界的上游非 2xx 正文替换为统一错误 JSON，避免把上游原始错误页透传给客户端。
func normalizeUpstreamError(resp *http.Response) {
	rawBody, _ := io.ReadAll(io.LimitReader(resp.Body, maxUpstreamErrorBytes))
	_ = resp.Body.Close()
	status, body := response.NormalizeUpstreamError(resp.StatusCode, rawBody)
	resp.StatusCode = status
	resp.Status = fmt.Sprintf("%d %s", status, http.StatusText(status))
	resp.ContentLength = int64(len(body))
	resp.TransferEncoding = nil
	resp.Trailer = nil
	resp.Header = make(http.Header)
	resp.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp.Header.Set("Content-Length", strconv.Itoa(len(body)))
	resp.Body = io.NopCloser(bytes.NewReader(body))
}
