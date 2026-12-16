// providers.go 定义供应商地址与密钥配置，并加载以供应商名称为键的 JSON 配置表。

package config

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
)

type Provider struct {
	BaseURL string `json:"base_url"`
	APIKey  string `json:"api_key"`
}

// LoadProviders 读取供应商 JSON 文件，拒绝空列表和无法与请求头匹配的名称。
// 供应商地址的有效性由后续代理初始化检查。
func LoadProviders(path string) (map[string]Provider, error) {
	// 读取独立的供应商配置文件，读取与解析错误都保留底层原因供启动日志排查。
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read provider config: %w", err)
	}
	// JSON 顶层键作为 models.json 引用的供应商名称，值保存对应的上游地址与密钥。
	var providers map[string]Provider
	if err := json.Unmarshal(data, &providers); err != nil {
		return nil, fmt.Errorf("decode provider config: %w", err)
	}
	// 空对象和 null 都无法提供可用路由，因此不允许以空供应商列表启动。
	if len(providers) == 0 {
		return nil, fmt.Errorf("no providers configured")
	}
	for name := range providers {
		// 模型规格按名称精确引用供应商，名称不能包含首尾空白。
		if name == "" || name != strings.TrimSpace(name) {
			return nil, fmt.Errorf("invalid provider name: %q", name)
		}
	}
	return providers, nil
}
