package provider

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
)

// Provider 保存供应商连接信息。
type Provider struct {
	BaseURL string `json:"base_url"`
	APIKey  string `json:"api_key"`
}

// Load 加载供应商配置。
func Load(path string) (map[string]Provider, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read provider config: %w", err)
	}

	var providers map[string]Provider

	if err := json.Unmarshal(data, &providers); err != nil {
		return nil, fmt.Errorf("decode provider config: %w", err)
	}

	if len(providers) == 0 {
		return nil, fmt.Errorf("no providers configured")
	}

	for name, item := range providers {
		if strings.TrimSpace(name) == "" || name != strings.TrimSpace(name) {
			return nil, fmt.Errorf("invalid provider name: %q", name)
		}

		if strings.TrimSpace(item.BaseURL) == "" {
			return nil, fmt.Errorf("provider %q: base_url is required", name)
		}
	}

	return providers, nil
}

// NewProxy 创建 OpenAI 兼容反向代理。
func NewProxy(
	cfg Provider,
	transport http.RoundTripper,
) (*httputil.ReverseProxy, error) {
	target, err := url.Parse(strings.TrimSpace(cfg.BaseURL))
	if err != nil {
		return nil, fmt.Errorf("parse base_url: %w", err)
	}

	if target.Host == "" ||
		(target.Scheme != "http" && target.Scheme != "https") {
		return nil, fmt.Errorf("invalid provider base_url")
	}

	if target.User != nil || target.RawQuery != "" || target.Fragment != "" {
		return nil, fmt.Errorf("base_url must not contain credentials, query or fragment")
	}

	basePath := strings.TrimRight(target.Path, "/")

	if strings.HasSuffix(basePath, "/chat/completions") {
		return nil, fmt.Errorf("base_url must not include /chat/completions")
	}

	target.Path = basePath
	target.RawPath = ""
	target = target.JoinPath("chat", "completions")

	if transport == nil {
		transport = http.DefaultTransport
	}

	return &httputil.ReverseProxy{
		Transport: transport,

		// SSE 流式响应立即刷新。
		FlushInterval: -1,

		Rewrite: func(r *httputil.ProxyRequest) {
			// 设置上游地址。
			r.SetURL(target)

			// 固定上游请求路径。
			r.Out.URL.Path = target.Path
			r.Out.URL.RawPath = target.RawPath

			// 重建请求头，隔离调用端认证信息。
			r.Out.Header = make(http.Header)

			r.Out.Header.Set("Content-Type", "application/json")
			r.Out.Header.Set(
				"Accept",
				"application/json, text/event-stream",
			)

			if encoding := r.In.Header.Get("Content-Encoding"); encoding != "" {
				r.Out.Header.Set("Content-Encoding", encoding)
			}

			// 使用网关保存的供应商 APIKey。
			if cfg.APIKey != "" {
				r.Out.Header.Set(
					"Authorization",
					"Bearer "+cfg.APIKey,
				)
			}
		},

		// 处理 SSE 响应。
		ModifyResponse: func(resp *http.Response) error {
			if strings.HasPrefix(
				strings.ToLower(resp.Header.Get("Content-Type")),
				"text/event-stream",
			) {
				resp.Header.Set("X-Accel-Buffering", "no")
			}

			return nil
		},

		// 处理上游连接异常。
		ErrorHandler: func(
			w http.ResponseWriter,
			r *http.Request,
			_ error,
		) {
			if r.Context().Err() != nil {
				return
			}

			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadGateway)

			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": map[string]string{
					"message": "upstream request failed",
					"type":    "upstream_error",
				},
			})
		},
	}, nil
}
