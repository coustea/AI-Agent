package relay

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"go.uber.org/zap"
)

func newProxy(name string, cfg config.Provider) (*httputil.ReverseProxy, error) {
	target, err := chatCompletionsURL(cfg.BaseURL)
	if err != nil {
		return nil, err
	}
	logger := zap.L().With(zap.String("provider", name))
	proxyLog, err := zap.NewStdLogAt(logger, zap.ErrorLevel)
	if err != nil {
		return nil, fmt.Errorf("configure proxy error log: %w", err)
	}

	return &httputil.ReverseProxy{
		ErrorLog: proxyLog,
		// 立即刷新上游数据，让客户端在生成结束前就能收到 SSE 事件。
		FlushInterval: -1,
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(target)
			// SetURL 会拼上网关路由，这里只保留供应商接口路径和客户端查询参数。
			r.Out.URL.Path = target.Path
			r.Out.URL.RawPath = target.RawPath

			// 重建请求头，避免将客户端的 Authorization 和 Cookie 发给供应商。
			r.Out.Header = make(http.Header)
			r.Out.Header.Set("Content-Type", "application/json")
			r.Out.Header.Set("Accept", "application/json, text/event-stream")
			if encoding := r.In.Header.Get("Content-Encoding"); encoding != "" {
				r.Out.Header.Set("Content-Encoding", encoding)
			}
			if cfg.APIKey != "" {
				r.Out.Header.Set("Authorization", "Bearer "+cfg.APIKey)
			}
		},
		ModifyResponse: disableSSEBuffering,
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			requestLog := logger.With(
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

			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadGateway)
			_ = json.NewEncoder(w).Encode(map[string]map[string]string{
				"error": {
					"message": "upstream request failed",
					"type":    "upstream_error",
				},
			})
		},
	}, nil
}

func disableSSEBuffering(resp *http.Response) error {
	contentType := strings.ToLower(resp.Header.Get("Content-Type"))
	if strings.HasPrefix(contentType, "text/event-stream") {
		// 提示下游 Nginx 关闭缓冲，及时传递每个事件。
		resp.Header.Set("X-Accel-Buffering", "no")
	}
	return nil
}

func chatCompletionsURL(baseURL string) (*url.URL, error) {
	target, err := url.Parse(strings.TrimSpace(baseURL))
	if err != nil {
		return nil, fmt.Errorf("parse base_url: %w", err)
	}
	if target.Host == "" || (target.Scheme != "http" && target.Scheme != "https") {
		return nil, fmt.Errorf("invalid provider base_url")
	}
	if target.User != nil || target.RawQuery != "" || target.Fragment != "" {
		return nil, fmt.Errorf("base_url must not contain credentials, query or fragment")
	}
	basePath := strings.TrimRight(target.Path, "/")
	if strings.HasSuffix(basePath, "/chat/completions") {
		return nil, fmt.Errorf("base_url must not include /chat/completions")
	}

	// 根地址也从 / 开始拼接，保证转发请求的路径以斜杠开头。
	target.Path = path.Join("/", basePath, "chat/completions")
	target.RawPath = ""
	return target, nil
}
