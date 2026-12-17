// catalog.go 负责模型规格与供应商配置的关联查询，是模型路由的唯一入口。
// 它不计算 Token、不转换请求参数，也不持有任何连接状态。
package model

import (
	"errors"
	"fmt"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

var (
	ErrModelNotFound    = errors.New("model not found")
	ErrProviderNotFound = errors.New("provider not found")
)

// Target 是一次模型解析的结果：公开模型名、规格、供应商连接信息与真实上游模型名。
type Target struct {
	Name          string
	Spec          config.ModelSpec
	ProviderName  string
	Provider      config.Provider
	UpstreamModel string
}

// ModelInfo 是模型目录列表的对外条目。它只暴露选择模型所需的公开能力，
// 不包含 Provider 的 BaseURL、API Key 或其他连接配置。
type ModelInfo struct {
	Model            string `json:"model"`
	Provider         string `json:"provider"`
	ContextWindow    int    `json:"context_window"`
	MaxOutputTokens  int    `json:"max_output_tokens"`
	InputBudget      int    `json:"input_budget"`
	SupportsVision   bool   `json:"supports_vision"`
	SupportsTools    bool   `json:"supports_tools"`
	SupportsThinking bool   `json:"supports_thinking"`
}

// Catalog 保存启动时加载的模型规格与供应商连接配置。
type Catalog struct {
	models    map[string]config.ModelSpec
	providers map[string]config.Provider
}

// NewCatalog 校验模型引用的供应商与请求协议均存在，并返回只读目录。
func NewCatalog(models map[string]config.ModelSpec, providers map[string]config.Provider) (*Catalog, error) {
	for name, spec := range models {
		if _, ok := providers[spec.Provider]; !ok {
			return nil, fmt.Errorf("model %s references unknown provider %q", name, spec.Provider)
		}
		if err := validateRequestProfile(spec.RequestProfile); err != nil {
			return nil, fmt.Errorf("model %s: %w", name, err)
		}
	}
	return &Catalog{models: models, providers: providers}, nil
}

// Resolve 根据公开模型名查找规格与供应商；未知模型或供应商明确返回错误，不做回退。
func (c *Catalog) Resolve(model string) (Target, error) {
	model = strings.TrimSpace(model)
	spec, ok := c.models[model]
	if !ok {
		return Target{}, fmt.Errorf("%w: %s", ErrModelNotFound, model)
	}
	provider, ok := c.providers[spec.Provider]
	if !ok {
		return Target{}, fmt.Errorf("%w: %s", ErrProviderNotFound, spec.Provider)
	}
	upstream := spec.UpstreamModel
	if upstream == "" {
		upstream = model
	}
	return Target{Name: model, Spec: spec, ProviderName: spec.Provider, Provider: provider, UpstreamModel: upstream}, nil
}
