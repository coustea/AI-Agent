// providers.go 定义 Provider 连接、回答模型规格和模型参数结构，并严格加载 provider.json 与 model.json。
// model.json 中每项直接声明模型能力与该模型自己的参数映射，不引用共享配置。
// Provider 只描述访问 OpenAI 兼容端点所需的地址、密钥和可选会话头；
// 本文件负责配置加载与结构契约校验，运行时路由及 Provider/模型引用校验由 llm.NewCatalog 完成。
package config

import (
	"fmt"
	"slices"
	"strings"
)

// Provider 是所有渠道共用的连接结构；SessionHeader 为空表示不转发会话标识。
type Provider struct {
	BaseURL       string `json:"base_url"`
	APIKey        string `json:"api_key"`
	SessionHeader string `json:"session_header"`
}

// ModelSpec 是一个对外开放的回答模型及其绑定的连接、能力和请求参数。
// 每个模型直接持有自身适用的请求参数映射，不引用共享的通用配置或供应商分支。
type ModelSpec struct {
	ID               string                    `json:"id" mapstructure:"id"`
	Provider         string                    `json:"provider" mapstructure:"provider"`
	UpstreamModel    string                    `json:"upstream_model" mapstructure:"upstream_model"`
	Inputs           []string                  `json:"inputs" mapstructure:"inputs"`
	SupportsTools    bool                      `json:"supports_tools" mapstructure:"supports_tools"`
	ContextWindow    int                       `json:"context_window" mapstructure:"context_window"`
	MaxOutputTokens  int                       `json:"max_output_tokens" mapstructure:"max_output_tokens"`
	OutputLimitField string                    `json:"output_limit_field" mapstructure:"output_limit_field"`
	Temperature      *SamplingRange            `json:"temperature" mapstructure:"temperature"`
	TopP             *SamplingRange            `json:"top_p" mapstructure:"top_p"`
	StreamUsage      bool                      `json:"stream_usage" mapstructure:"stream_usage"`
	Reasoning        map[string]map[string]any `json:"reasoning" mapstructure:"reasoning"`
}

// SamplingRange 是模型接受的一个采样字段范围。
type SamplingRange struct {
	Min float64 `json:"min" mapstructure:"min"`
	Max float64 `json:"max" mapstructure:"max"`
}

// ModelRegistry 是 model.json 的完整结构：显式登记且各自携带请求参数的模型数组。
// Models 的顺序同时决定默认模型（第一项），所以使用数组而不是无序映射。
type ModelRegistry struct {
	Models []ModelSpec `json:"models"`
}

// reasoningModes 是前端与网关共享的唯一规范思考模式；旧伪档位和任意字符串不再接受。
var reasoningModes = []string{"off", "low", "high", "max"}

// ValidReasoningMode 判断模式是否属于网关支持的规范集合。
func ValidReasoningMode(mode string) bool {
	return slices.Contains(reasoningModes, mode)
}

// validateModelReasoning 校验单个模型完整声明四种规范思考模式及非空字段路径。
// 缺失或未知模式会让请求无法精确控制上游思考，因此必须在启动阶段拒绝而不是运行时静默省略。
func validateModelReasoning(modelID string, reasoning map[string]map[string]any) error {
	for mode := range reasoning {
		if !ValidReasoningMode(mode) {
			return fmt.Errorf("model %q has unsupported reasoning mode %q", modelID, mode)
		}
	}
	for _, mode := range reasoningModes {
		fields, ok := reasoning[mode]
		if !ok || len(fields) == 0 {
			return fmt.Errorf("model %q must map reasoning mode %q to at least one upstream field", modelID, mode)
		}
		for path := range fields {
			if strings.TrimSpace(path) == "" {
				return fmt.Errorf("model %q reasoning mode %q has an empty field path", modelID, mode)
			}
		}
	}
	return nil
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

// LoadModels 严格读取 model.json 的模型清单并校验启动不变量。
// 模型 ID、Provider 与上游模型都会原地规范化；未知字段、重复模型 ID、
// 不完整思考映射或非法上下文预算都会阻止启动，不保留旧配置路径。
func LoadModels(path string) (*ModelRegistry, error) {
	var registry ModelRegistry
	if err := decodeJSONFile(path, &registry); err != nil {
		return nil, fmt.Errorf("load model config: %w", err)
	}
	if err := validateModels(&registry); err != nil {
		return nil, err
	}
	return &registry, nil
}

// validateModels 规范化并校验模型目录契约：至少一个模型、ID 唯一且每项参数预算有效。
// Provider 与上游模型引用由 llm.NewCatalog 在构建目录时统一校验。
// 函数会原地规范化 registry.Models 中参与路由与查表的字段。
func validateModels(registry *ModelRegistry) error {
	// 至少需要一个可路由的聊天模型，否则服务启动后所有推理请求都无法解析模型。
	if len(registry.Models) == 0 {
		return fmt.Errorf("at least one chat model is required")
	}
	// 使用规范化后的公开 ID 维护去重集合，防止重复定义互相覆盖。
	seen := make(map[string]bool, len(registry.Models))
	for i := range registry.Models {
		// 取切片元素指针原地规范化，确保校验后的 Registry 与后续路由看到同一份字段。
		model := &registry.Models[i]
		// 规范化参与路由与查表的字段，避免带首尾空白的 ID 启动后无法解析。
		model.ID = strings.TrimSpace(model.ID)
		model.Provider = strings.TrimSpace(model.Provider)
		model.UpstreamModel = strings.TrimSpace(model.UpstreamModel)
		// 空 ID 不能作为公开模型名，重复 ID 会覆盖目录项，两类情况都在启动时拒绝。
		if model.ID == "" || seen[model.ID] {
			return fmt.Errorf("model id %q is invalid or duplicated", model.ID)
		}
		seen[model.ID] = true
		// 每个模型都必须完整声明自身思考映射，缺失或未知模式在启动阶段 fail-closed。
		if err := validateModelReasoning(model.ID, model.Reasoning); err != nil {
			return err
		}
		// 上下文窗口与最大输出上限都必须为正，且输出严格小于窗口，
		// 避免出现无法为输入留出空间的明显错误定义；安全余量由运行时再按比例计算。
		if model.ContextWindow <= 0 || model.MaxOutputTokens <= 0 || model.MaxOutputTokens >= model.ContextWindow {
			return fmt.Errorf("model %s has invalid context_window or max_output_tokens", model.ID)
		}
	}
	return nil
}
