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

func LoadProviders(path string) (map[string]Provider, error) {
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
	for name := range providers {
		// 请求头会去掉首尾空格，配置名必须能被原样匹配。
		if name == "" || name != strings.TrimSpace(name) {
			return nil, fmt.Errorf("invalid provider name: %q", name)
		}
	}
	return providers, nil
}
