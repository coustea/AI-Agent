// provider.go 维护网关内置厂商表，并按 model.json 声明为每个厂商构建共享的反向代理。
// 模型规格与配置校验由 config 包完成；本文件只负责厂商识别、请求编译分派与代理装配。
package provider

import (
	"fmt"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
)

// vendor 描述单个厂商在网关中的协议差异：可选会话头、请求体编译函数与可选的启动规格校验。
// validate 在 Build 阶段检查模型是否属于厂商已知协议档案，缺失时阻止启动而不是到请求期才回落。
type vendor struct {
	sessionHeader string
	compile       func(config.ModelSpec, *ChatRequest) ([]byte, error)
	validate      func(config.ModelSpec) error
}

// vendors 是网关支持的全部厂商；新增厂商需在本包新增厂商文件并在此登记。
var vendors = map[string]vendor{
	NVIDIA:     nvidiaVendor,
	OpenCodeGo: openCodeGoVendor,
}

// Compile 按 spec.Provider 分派厂商编译函数，生成最终发往上游的请求体。
// 未注册厂商返回错误；spec 已由 config 校验，本函数不再重复校验模型规格。
func Compile(spec config.ModelSpec, req *ChatRequest) ([]byte, error) {
	v, ok := vendors[strings.TrimSpace(spec.Provider)]
	if !ok {
		return nil, fmt.Errorf("unsupported provider %q", spec.Provider)
	}
	return v.compile(spec, req)
}

// Build 为 model.json 声明的每个活跃厂商构建一次共享反向代理，所有模型复用同一厂商处理器与 HTTP 传输层。
// registry 必须已由 config.LoadModels 校验；厂商未在 vendors 注册、厂商模型缺少协议档案或 providers
// 缺少任一活跃厂商配置时返回错误。返回按厂商名索引的处理器与释放传输层空闲连接的关闭函数；
// 出错时由内部 defer 统一关闭传输层，不留半初始化资源。
func Build(registry *config.ModelRegistry, providers map[string]config.ProviderConfig, baseLog *zap.Logger) (handlers map[string]http.Handler, closeFn func(), err error) {
	if registry == nil {
		return nil, nil, fmt.Errorf("model registry is required")
	}
	transport := proxy.SharedTransport()
	// 构建中途任一厂商失败都必须关闭共享传输层，避免启动失败路径遗留连接池。
	defer func() {
		if err != nil {
			transport.CloseIdleConnections()
		}
	}()

	names := registry.ProviderNames()
	handlers = make(map[string]http.Handler, len(names))
	for _, name := range names {
		v, ok := vendors[name]
		if !ok {
			return nil, nil, fmt.Errorf("no provider implementation registered for %q", name)
		}
		// 模型协议档案缺失属于配置错误，在构建任何代理前逐模型拒绝，避免运行期回退到未知字段语义。
		if v.validate != nil {
			for _, spec := range registry.Models {
				if spec.Provider != name {
					continue
				}
				if err := v.validate(spec); err != nil {
					return nil, nil, fmt.Errorf("model %s: %w", spec.ID, err)
				}
			}
		}
		cfg, ok := providers[name]
		if !ok {
			return nil, nil, fmt.Errorf("provider %s is missing in provider.json", name)
		}
		handler, buildErr := proxy.NewProxy(proxy.Config{
			Provider:      name,
			BaseURL:       cfg.BaseURL,
			APIKey:        cfg.APIKey,
			SessionHeader: v.sessionHeader,
		}, transport, baseLog)
		if buildErr != nil {
			return nil, nil, fmt.Errorf("provider %s: %w", name, buildErr)
		}
		handlers[name] = handler
	}
	return handlers, transport.CloseIdleConnections, nil
}
