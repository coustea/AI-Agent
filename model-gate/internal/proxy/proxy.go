// Package proxy 负责改写代理请求、注入供应商认证并处理流式响应、传输错误与上游错误归一化。
// 它只消费服务层预处理后的请求体与 Provider 配置，不解析模型档案、不缓冲 SSE，也不直接记录 Usage；
// 上游错误体通过 response 包归一化为统一聊天错误，长流取消依赖请求 Context。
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

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"go.uber.org/zap"
)

// maxUpstreamErrorBytes 限制读取 Providers 错误正文的大小，避免异常上游用超大响应耗尽网关内存。
const maxUpstreamErrorBytes = 64 << 10

// BodyObserver 包装上游响应体，让调用方记录传输是干净 EOF 还是出错终止。
// 代理自身不缓冲也不解析 SSE，
// 只向消费方提供观察钩子。
type BodyObserver interface {
	// ObserveBody 包装并返回新的响应体读取器，供调用方观察读取是干净 EOF 还是出错终止；
	// 实现不得缓冲整段响应或改变数据内容，并须转发 Close 释放上游连接。
	ObserveBody(io.ReadCloser) io.ReadCloser
}

type bodyObserverKey struct{}

// WithBodyObserver 把响应体观察钩子挂到请求上下文，
// 供计量响应写出器使用，
// 避免代理耦合 Usage、Token 或模型路由。
// observer 应非 nil 且在 modifyResponse 阶段只调用一次；返回派生 Context，不修改原 Context。
func WithBodyObserver(ctx context.Context, observer BodyObserver) context.Context {
	// bodyObserverKey{} 是未导出空结构键，避免与调用方自定义 Context 键碰撞；派生 Context 保留原取消链。
	return context.WithValue(ctx, bodyObserverKey{}, observer)
}

// sharedTransport 为所有供应商代理构建一个共享的有界传输层。
// ResponseHeaderTimeout 限定上游返回响应头前的等待；不设整体客户端超时，
// 因为合法的长 SSE 可能持续数分钟，
// 由请求上下文负责取消。
// 返回的 Transport 由 NewHandlers 生命周期内所有代理共享，关闭时统一释放空闲连接。
func sharedTransport() *http.Transport {
	transport, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		// DefaultTransport 被测试或运行环境替换为非 *http.Transport 时构造兜底传输层，仍支持环境代理设置。
		transport = &http.Transport{Proxy: http.ProxyFromEnvironment}
	} else {
		// Clone 避免修改进程全局 DefaultTransport 的连接池与超时配置，同时保留其 TLS、HTTP/2 和代理默认值。
		transport = transport.Clone()
	}
	// 建连超时限定 10 秒，避免不可达上游长期占用请求 goroutine；KeepAlive 30 秒用于探测长连接对端失效。
	transport.DialContext = (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	// 仅限制等待响应头（5 分钟），覆盖上游返回响应头前的慢处理；不设置 Client.Timeout，长 SSE 由请求 Context 取消。
	transport.ResponseHeaderTimeout = 5 * time.Minute
	// 共享连接池按全局和单主机限制空闲连接数量与存活时间，避免长期运行积累过多空闲 socket。
	transport.IdleConnTimeout = 90 * time.Second
	transport.MaxIdleConns = 100
	transport.MaxIdleConnsPerHost = 16
	return transport
}

// upstreamUserAgent 标识真实调用产品，避免向上游暴露通用 HTTP 库客户端名称。
const upstreamUserAgent = "Mentorly/1.0"

// upstream 保存供应商固定配置，供标准库反向代理的请求和错误回调使用。
type upstream struct {
	target        *url.URL
	apiKey        string
	sessionHeader string
	log           *zap.Logger
}

// NewHandlers 在启动时校验全部供应商并构建代理表及空闲连接关闭回调；
// 请求只能选择已配置的目标，关闭回调由装配入口直接持有，不依赖探测 Handler 内部类型。
// 返回的 map 以 Provider 名称为键；任一供应商非法即整体失败并清理共享连接池，不返回部分可用代理。
// baseLog 可为 nil（经 logger.Default 回退静默日志）；调用方须在服务关闭时执行返回的关闭回调释放空闲连接。
func NewHandlers(providers map[string]config.Provider, baseLog *zap.Logger) (map[string]http.Handler, func(), error) {
	// nil 日志器回退为静默日志器，保证启动日志和代理错误日志调用不空指针。
	log := logger.Default(baseLog)
	handlers := make(map[string]http.Handler, len(providers))
	// 所有供应商共享同一传输层与连接池，减少重复默认配置，并由一个关闭回调统一释放。
	transport := sharedTransport()
	for name, cfg := range providers {
		// 为每个供应商派生带 provider 字段的日志器，代理内部日志与 errorHandler 都自动携带该字段。
		providerLog := log.With(zap.String("provider", name))
		p, err := newProxy(cfg, transport, providerLog)
		if err != nil {
			// 启动阶段任一供应商失败即整体失败；先关闭已共享的连接池，避免装配中途返回泄漏资源。
			transport.CloseIdleConnections()
			return nil, nil, fmt.Errorf("provider %s: %w", name, err)
		}
		handlers[name] = p
		// 启动日志仅记录 base_url 字段，不记录 API Key 或 SessionHeader 配置值。
		providerLog.Info("provider proxy initialized", zap.String("base_url", cfg.BaseURL))
	}
	return handlers, transport.CloseIdleConnections, nil
}

// newProxy 为单个供应商构建支持普通 JSON 和 SSE 的反向代理。
// 校验 BaseURL 必须是带 Host 的 http/https 地址，将 base path 规范拼接到 chat/completions；
// transport 由 NewHandlers 创建并在所有供应商间共享，本函数不关闭它；log 必须非 nil 且已带 provider 字段。
// 返回错误表示地址校验或标准库错误日志适配失败，本阶段不发起网络请求。
func newProxy(cfg config.Provider, transport *http.Transport, log *zap.Logger) (http.Handler, error) {
	// 启动时解析并拼好完整对话接口地址，避免每次请求重复解析供应商配置。
	// 去除 BaseURL 首尾空白，防止配置中的多余空白导致解析得到意外路径或失败。
	target, err := url.Parse(strings.TrimSpace(cfg.BaseURL))
	if err != nil {
		return nil, fmt.Errorf("parse base_url: %w", err)
	}
	// 要求绝对 HTTP(S) 地址且 Host 非空，拒绝相对路径或 ftp 等非代理协议，避免请求阶段才出现传输错误。
	if (target.Scheme != "http" && target.Scheme != "https") || target.Host == "" {
		return nil, fmt.Errorf("invalid provider base_url")
	}
	// path.Join 保留配置中的 base path 前缀并清理重复斜杠，在其下固定追加 chat/completions。
	target.Path = path.Join("/", target.Path, "chat/completions")
	// 清空可能来自转义 BaseURL 的 RawPath，使实际请求使用上面规范化后的 Path。
	target.RawPath = ""

	// 代理内部的响应复制错误使用标准库日志接口，此出口沿用带 provider 字段的注入日志器。
	// 限制为 ErrorLevel，避免标准库日志把非错误内部信息写入业务日志。
	proxyLog, err := zap.NewStdLogAt(log, zap.ErrorLevel)
	if err != nil {
		return nil, fmt.Errorf("configure proxy error log: %w", err)
	}

	// 保存服务端供应商凭据与可选会话头；这些值不会进入日志或客户端响应。
	p := &upstream{
		target:        target,
		apiKey:        cfg.APIKey,
		sessionHeader: cfg.SessionHeader,
		log:           log,
	}
	return &httputil.ReverseProxy{
		// 标准库内部响应复制错误交给注入日志器（已带 provider 字段），而非进程全局标准日志。
		ErrorLog: proxyLog,
		// 所有供应商共享有界连接池与响应头超时；SSE 仍由请求 Context 取消。
		Transport: transport,
		// 立即刷新上游数据，让客户端在生成结束前就能收到 SSE 事件。
		// FlushInterval=-1 表示每次写入都刷新，避免默认缓冲把流式响应攒到结束才下发。
		FlushInterval: -1,
		// 转发请求只消费一次：POST 请求体不可重放，Transport 不会自动重发以绕过 call_id 幂等。
		Rewrite: p.rewrite,
		// 写回响应前删除或调整网关控制的响应头；成功响应的状态码与正文由代理透传，
		// 非 2xx 由 ModifyResponse 归一化为统一错误体。
		// ErrorHandler 只处理传输失败并返回统一 OpenAI 502。
		ModifyResponse: modifyResponse,
		ErrorHandler:   p.errorHandler,
	}, nil
}

// rewrite 改写发往上游的请求目标和请求头，隔离客户端敏感头并注入供应商认证。
// 这里是出站请求头的唯一构造点；调用方只需准备请求体和长度，不应再自行删改上游头。
// r.Out 的请求体与长度由服务层准备为编译后字节，本函数不读取或重写 Body/ContentLength。
// 它只信任服务端 Provider 配置，不将客户端认证头、Cookie、X-Session-ID 或 Transfer/Trailer 元数据转发给上游。
func (p *upstream) rewrite(r *httputil.ProxyRequest) {
	// 只改写发往上游的请求，客户端原请求仍供访问日志和取消信号传递使用。
	r.SetURL(p.target)
	// SetURL 会拼上网关路由，这里只保留供应商接口路径和客户端查询参数。
	// RawPath 同步清空为目标的空值，避免带转义的入站路径影响实际发往上游的路径。
	r.Out.URL.Path = p.target.Path
	r.Out.URL.RawPath = p.target.RawPath

	// 重建请求头，避免将客户端的 Authorization 和 Cookie 发给供应商。
	// 同时丢弃入站 chunked/trailer 元数据，出站请求体只由调用方准备的长度与头描述。
	r.Out.Header = make(http.Header)
	r.Out.TransferEncoding = nil
	r.Out.Trailer = nil
	// 出站请求体是编译后的未压缩 JSON；Accept 同时声明 JSON 与 SSE，供上游按 stream 字段返回对应响应。
	r.Out.Header.Set("Content-Type", "application/json")
	r.Out.Header.Set("Accept", "application/json, text/event-stream")
	// 使用产品标识而非 Go 默认客户端名称，符合供应商侧调用来源识别。
	r.Out.Header.Set("User-Agent", upstreamUserAgent)
	// 调用方提交的 Content-Encoding 已在 Handler 协议边界处理，出站请求体始终是
	// 重新编译后的未压缩 JSON，因此绝不沿用客户端的编码说明。
	// 渠道私有会话头由网关从 X-Run-ID 派生；没有调用关联时生成一次性随机标识，
	// 不读取客户端自带的 X-Session-ID。
	if p.sessionHeader != "" {
		// 有 Run ID 时复用它作为会话关联；为空才生成新随机值，绝不读取客户端 X-Session-ID 控制私有会话头。
		sessionID := r.In.Header.Get("X-Run-ID")
		if sessionID == "" {
			// 每次无 Run ID 的调用生成 16 字节（128 位）随机值并编码为 32 位十六进制，避免跨请求串联会话。
			// Go 标准库保证 crypto/rand.Read 返回时填满切片且不返回错误，失败会直接崩溃，因此有意忽略错误返回值。
			random := make([]byte, 16)
			_, _ = rand.Read(random)
			sessionID = hex.EncodeToString(random)
		}
		// 会话头值来源于 Run ID 或网关随机数，其他客户端头（如 X-Session-ID）不会被转发。
		r.Out.Header.Set(p.sessionHeader, sessionID)
	}
	// 上游认证只使用服务端保存的密钥，客户端提供的认证头不会被沿用。
	// 未配置 API Key 的供应商不发送 Authorization，且不能从重建头前的客户端头兜底。
	if p.apiKey != "" {
		r.Out.Header.Set("Authorization", "Bearer "+p.apiKey)
	}
}

// modifyResponse 保留网关的请求 ID 和跨域策略，为 SSE 响应关闭下游代理缓冲，
// 并把上游非 2xx 错误归一化为网关统一错误体。
// 它只调整 resp 的 Header/Status/Body，不修改上游成功响应的状态码与正文，也不自行写出响应；
// 返回错误当前恒为 nil，由 ReverseProxy 继续复制头并写回客户端。请求 ID、CORS 和调用关联头由网关中间件
// 设置在外层 ResponseWriter 上，因此删除上游同名头不会清掉网关值。
func modifyResponse(resp *http.Response) error {
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		// 非 2xx 统一归一化错误体；先读取并关闭旧 Body，再交给下方观察器包装替换后的响应体。
		normalizeUpstreamError(resp)
	}
	// 记录上游 Body 是否干净读到 EOF，供计量响应写出器判断流是否真正终结。
	// BodyObserver 来自出站请求 Context，仅计量调用链会注入；不存在时原样透传响应体。
	if observer, ok := resp.Request.Context().Value(bodyObserverKey{}).(BodyObserver); ok {
		resp.Body = observer.ObserveBody(resp.Body)
	}
	// 请求 ID 与调用关联 ID 由网关控制，避免上游响应头覆盖客户端回显值。
	// 这三个头已由外层中间件写到客户端响应 writer，删除上游副本避免重复或覆盖网关值。
	resp.Header.Del("X-Request-ID")
	resp.Header.Del("X-Run-ID")
	resp.Header.Del("X-Call-ID")

	// 反向代理会追加上游响应头，重复的 Allow-Origin 会导致浏览器拒绝响应。
	// 删除所有上游 Access-Control-*，让最外层 CORS 中间件成为跨域策略唯一来源，防止上游放大允许来源或携带凭据。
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

// errorHandler 处理上游传输失败：请求 Context 已结束时只记调试日志，其余情况返回统一 502 错误体。
// Context 结束包括客户端断开、超时或计量租约失效取消 Call.Context；此时只记 Debug 并直接返回，
// 不写出 502，租约失效场景由外层计量 ResponseWriter.Finish 以 503 收尾。其他失败记录带 provider、
// request_id 与上游目标的 Error 日志，并写出聊天协议使用的 OpenAI 502 错误体。
func (p *upstream) errorHandler(w http.ResponseWriter, r *http.Request, err error) {
	// p.log 已附带 provider 字段，这里显式附带 request_id 与实际访问的上游目标。
	// 只记录 URL.Host 和 Path，不记录查询串，避免查询参数中的敏感值进入日志。
	requestLog := p.log.With(
		logger.RequestIDField(r.Context()),
		zap.String("upstream_host", r.URL.Host),
		zap.String("upstream_path", r.URL.Path),
		zap.Error(err),
	)
	if r.Context().Err() != nil {
		// 请求上下文已取消、超时，或计量租约失效取消 Call.Context：结束转发，不记为上游故障。
		// 此处不写 502；客户端断开时外层放弃写出，租约失效则由外层 ResponseWriter.Finish 写 503。
		requestLog.Debug("client canceled request")
		return
	}
	// 非上下文原因的上游失败记 Error 日志；错误详情只进入服务端日志，对外返回通用文案。
	requestLog.Error("upstream request failed", zap.String("method", r.Method))

	// 此处处理传输错误并返回 502；上游正常返回的 4xx、5xx 不走这个分支。
	// 代理只服务聊天协议端点，使用 OpenAI 错误体，502 由 response 包统一映射为 upstream_error 类型。
	response.OpenAIError(w, http.StatusBadGateway, "upstream request failed", "")
}

// normalizeUpstreamError 将有界的 Providers 非 2xx 正文替换为统一错误 JSON。
// 替换上游 Header 时只保留网关新生成的 JSON 头；中间件设置在客户端 writer 上的
// 请求 ID、CORS 与调用关联头不在 resp.Header 中，因此不会被清掉。
// 读取上限为 64 KiB，忽略读取与关闭错误；函数原地改写 resp 且无返回值，4xx（含 429）/5xx 保持原状态，
// 其余非 2xx 状态由 response.NormalizeUpstreamError 转为 502 并生成归一化正文。
func normalizeUpstreamError(resp *http.Response) {
	// 最多读取 64 KiB 上游错误正文，防止异常大响应耗尽网关内存；读取与关闭错误被忽略，因为随后总会替换 Body。
	rawBody, _ := io.ReadAll(io.LimitReader(resp.Body, maxUpstreamErrorBytes))
	// 旧响应体必须关闭以归还上游连接；即使读取被截断或失败，也不能继续持有连接。
	_ = resp.Body.Close()
	// 复用 response 包的唯一归一化实现：保留上游 4xx/429/5xx 状态，其余非 2xx 转 502，并提取有长度上限的消息与错误码。
	status, body := response.NormalizeUpstreamError(resp.StatusCode, rawBody)
	resp.StatusCode = status
	// Status 与 StatusCode 必须同步，ReverseProxy 日志或下游读取 Status 时不会看到旧状态文本。
	resp.Status = fmt.Sprintf("%d %s", status, http.StatusText(status))
	// 响应体已替换为长度确定的内存字节，同步 ContentLength 并清除 chunked/Trailer 声明，避免传输层继续按旧分块协议读取。
	resp.ContentLength = int64(len(body))
	resp.TransferEncoding = nil
	// 归一化已读取并替换原响应体，旧 Trailer 不能继续在反向代理收尾时回写错误响应头。
	resp.Trailer = nil
	// 丢弃全部上游头（包括原编码、长度、CORS、Trailer 和自定义头），只重建与归一化 JSON 匹配的头。
	resp.Header = make(http.Header)
	resp.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp.Header.Set("Content-Length", strconv.Itoa(len(body)))
	// 用新的内存读者替换响应体；旧 Body 已在上方关闭，下游只读取归一化后的错误 JSON。
	resp.Body = io.NopCloser(bytes.NewReader(body))
}
