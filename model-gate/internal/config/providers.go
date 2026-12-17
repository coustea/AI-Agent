// providers.go 定义供应商地址与密钥配置，并加载以供应商名称为键的 JSON 配置表。

package config

import (
	"fmt"
	"strings"
)

type Provider struct {
	BaseURL string `json:"base_url"`
	APIKey  string `json:"api_key"`
}

// LoadProviders 读取供应商 JSON 文件，拒绝空列表和无法与请求头匹配的名称。
// api_key 支持 ${NAME} 环境变量引用；除 llama.cpp 外必须提供非空密钥。
// 供应商地址的协议与路径由后续代理初始化检查。
func LoadProviders(path string) (map[string]Provider, error) {
	// JSON 顶层键作为 models.json 引用的供应商名称，值保存对应的上游地址与密钥。
	var providers map[string]Provider
	if err := decodeJSONFile(path, &providers); err != nil {
		return nil, fmt.Errorf("load provider config: %w", err)
	}
	// 空对象和 null 都无法提供可用路由，因此不允许以空供应商列表启动。
	if len(providers) == 0 {
		return nil, fmt.Errorf("no providers configured")
	}
	for name, provider := range providers {
		// 模型规格按名称精确引用供应商，名称不能包含首尾空白。
		if name == "" || name != strings.TrimSpace(name) {
			return nil, fmt.Errorf("invalid provider name: %q", name)
		}
		apiKey, err := expandEnvReferences(provider.APIKey)
		if err != nil {
			return nil, fmt.Errorf("provider %s api_key: %w", name, err)
		}
		if apiKey == "" && name != "llamacpp" {
			return nil, fmt.Errorf("provider %s api_key is required; llama.cpp may omit it", name)
		}
		provider.APIKey = apiKey
		provider.BaseURL = strings.TrimSpace(provider.BaseURL)
		providers[name] = provider
	}
	return providers, nil
}
