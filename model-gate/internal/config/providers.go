// providers.go 定义统一的 Provider 连接配置、回答模型和请求档案。
// Provider 只描述访问 OpenAI 兼容端点所需的地址、密钥和可选会话头；
// 模型能力与参数差异由同一配置文件中的 ModelSpec 和 ModelProfile 描述。
// 本文件负责配置加载与结构契约校验，运行时路由及 Provider/模型引用校验由 llm.NewCatalog 完成。
package config

import (
	"fmt"
	"strings"
)

// Provider 是所有渠道共用的连接结构；SessionHeader 为空表示不转发会话标识。
type Provider struct {
	BaseURL       string `json:"base_url"`
	APIKey        string `json:"api_key"`
	SessionHeader string `json:"session_header"`
}

// ModelSpec 是一个对外开放的回答模型及其绑定关系。
type ModelSpec struct {
	ID              string   `mapstructure:"id"`
	Provider        string   `mapstructure:"provider"`
	UpstreamModel   string   `mapstructure:"upstream_model"`
	Profile         string   `mapstructure:"profile"`
	Inputs          []string `mapstructure:"inputs"`
	SupportsTools   bool     `mapstructure:"supports_tools"`
	ContextWindow   int      `mapstructure:"context_window"`
	MaxOutputTokens int      `mapstructure:"max_output_tokens"`
}

// SamplingRange 是模型接受的一个采样字段范围。
type SamplingRange struct {
	Min float64 `mapstructure:"min"`
	Max float64 `mapstructure:"max"`
}

// ModelProfile 描述统一请求如何写入 OpenAI 请求。
// Reasoning 的键是统一思考模式，值是把普通点分路径写成常量的字段集合。
type ModelProfile struct {
	OutputLimitField string                    `mapstructure:"output_limit_field"`
	Temperature      *SamplingRange            `mapstructure:"temperature"`
	TopP             *SamplingRange            `mapstructure:"top_p"`
	StreamUsage      bool                      `mapstructure:"stream_usage"`
	Reasoning        map[string]map[string]any `mapstructure:"reasoning"`
}

// LoadProviders 读取 Provider JSON，规范化名称并展开 API Key 中的环境变量引用。
// 名称去空白后不得为空或互相冲突，结果表使用规范化名称作为模型路由键。
// path 是 Provider JSON 文件路径；返回 map 只包含名称非空且唯一的供应商。
// BaseURL 只去空白，URL 合法性由代理初始化校验；展开错误只包含供应商名和变量名，
// 绝不回显 API Key 内容。
func LoadProviders(path string) (map[string]Provider, error) {
	// 以供应商名为键严格解码整个 JSON，未知字段或类型错误会在这里暴露。
	var providers map[string]Provider
	if err := decodeJSONFile(path, &providers); err != nil {
		return nil, fmt.Errorf("load provider config: %w", err)
	}
	// 输出使用规范化后的独立 map，避免把带空白的原始键带入模型路由查找。
	normalized := make(map[string]Provider, len(providers))
	// 逐个规范化名称，并拒绝空名或去空白后冲突的供应商（例如 "a" 与 " a "）。
	for rawName, provider := range providers {
		name := strings.TrimSpace(rawName)
		if name == "" {
			return nil, fmt.Errorf("provider name is required")
		}
		// 重名会导致模型路由目标不确定，必须报错而不是静默覆盖其中一个定义。
		if _, exists := normalized[name]; exists {
			return nil, fmt.Errorf("provider name %q is duplicated", name)
		}
		// API Key 支持 ${NAME} 引用；错误只报告供应商名和变量名，不回显密钥值。
		apiKey, err := expandEnvReferences(provider.APIKey)
		if err != nil {
			return nil, fmt.Errorf("provider %s api_key: %w", name, err)
		}
		// 写回展开后的实际密钥，后续代理直接读取该字段而不再次解析引用。
		provider.APIKey = apiKey
		// 去掉 BaseURL 首尾空白，避免后续 URL 解析把不可见字符带入主机或路径。
		provider.BaseURL = strings.TrimSpace(provider.BaseURL)
		// 以规范化名称作为路由键存储，模型配置中的 provider 引用需与其完全匹配。
		normalized[name] = provider
	}
	return normalized, nil
}

// validateModels 规范化并校验启动装配依赖的模型清单契约：
// 至少一个模型、ID 唯一、档案存在且预算字段有效。
// Provider 与上游模型引用由 llm.NewCatalog 在构建目录时统一校验。
// 函数会原地规范化 cfg.Models 中参与路由与查表的字段，不修改 Profiles。
func validateModels(cfg *Config) error {
	// 至少需要一个可路由的聊天模型，否则服务启动后所有推理请求都无法解析模型。
	if len(cfg.Models) == 0 {
		return fmt.Errorf("at least one chat model is required")
	}
	// 使用规范化后的公开 ID 维护去重集合，防止重复定义互相覆盖。
	seen := make(map[string]bool, len(cfg.Models))
	for i := range cfg.Models {
		// 取切片元素指针原地规范化，确保校验后的 Config 与后续路由看到同一份字段。
		model := &cfg.Models[i]
		// 规范化参与路由与查表的字段，避免带首尾空白的 ID 启动后无法解析。
		model.ID = strings.TrimSpace(model.ID)
		model.Provider = strings.TrimSpace(model.Provider)
		model.UpstreamModel = strings.TrimSpace(model.UpstreamModel)
		model.Profile = strings.TrimSpace(model.Profile)
		// 空 ID 不能作为公开模型名，重复 ID 会覆盖目录项，两类情况都在启动时拒绝。
		if model.ID == "" || seen[model.ID] {
			return fmt.Errorf("model id %q is invalid or duplicated", model.ID)
		}
		seen[model.ID] = true
		// 模型必须引用已定义的请求档案，缺失档案会导致统一请求参数无法映射。
		if _, ok := cfg.Profiles[model.Profile]; !ok {
			return fmt.Errorf("model %s references unknown profile %q", model.ID, model.Profile)
		}
		// 上下文窗口与最大输出上限都必须为正，且输出严格小于窗口，
		// 避免出现无法为输入留出空间的明显错误定义；安全余量由运行时再按比例计算。
		if model.ContextWindow <= 0 || model.MaxOutputTokens <= 0 || model.MaxOutputTokens >= model.ContextWindow {
			return fmt.Errorf("model %s has invalid context_window or max_output_tokens", model.ID)
		}
	}
	return nil
}
