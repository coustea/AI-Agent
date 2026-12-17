// models.go 定义模型能力规格配置，并加载以模型 ID 为键的 JSON 规格表。
// 这里只负责模型能力与供应商关联，不保存连接信息、API Key 或调用逻辑。
package config

import (
	"fmt"
	"strings"
)

// ThinkingConfig 描述模型的思考能力；具体协议由 RequestProfile 对应的适配器实现。
type ThinkingConfig struct {
	Supported        bool     `json:"supported"`
	DefaultEffort    string   `json:"default_effort,omitempty"`
	SupportedEfforts []string `json:"supported_efforts,omitempty"`
	AllowDisable     *bool    `json:"allow_disable,omitempty"`
	Budget           bool     `json:"budget,omitempty"`
}

// AllowsDisable 返回模型是否允许通过 reasoning_effort=none 关闭思考。
// 未显式配置时由 supported_efforts 是否包含 none 决定，避免能力声明与开关冲突。
func (t ThinkingConfig) AllowsDisable() bool {
	if t.AllowDisable != nil {
		return *t.AllowDisable
	}
	for _, effort := range t.SupportedEfforts {
		if effort == "none" {
			return true
		}
	}
	return false
}

// ModelSpec 描述单个模型的客观能力规格，与供应商连接配置 provider.json 分离。
type ModelSpec struct {
	Provider        string         `json:"provider"`
	UpstreamModel   string         `json:"upstream_model,omitempty"`
	RequestProfile  string         `json:"request_profile,omitempty"`
	ContextWindow   int            `json:"context_window"`
	MaxOutputTokens int            `json:"max_output_tokens"`
	Tokenizer       string         `json:"tokenizer"`
	SupportsVision  bool           `json:"supports_vision"`
	SupportsTools   bool           `json:"supports_tools"`
	Thinking        ThinkingConfig `json:"thinking,omitempty"`
}

// thinkingEfforts 是网关统一接受的思考强度集合，适配器负责转换为各模型协议。
var thinkingEfforts = map[string]bool{
	"none": true, "minimal": true, "low": true,
	"medium": true, "high": true, "xhigh": true,
}

// LoadModels 读取模型规格 JSON 文件并校验必填能力字段。
// 模型 ID 必须非空且无首尾空白；供应商引用由 Model Catalog 在启动时校验。
func LoadModels(path string) (map[string]ModelSpec, error) {
	var models map[string]ModelSpec
	if err := decodeJSONFile(path, &models); err != nil {
		return nil, fmt.Errorf("load model config: %w", err)
	}
	if len(models) == 0 {
		return nil, fmt.Errorf("no models configured")
	}
	for model, spec := range models {
		if model == "" || model != strings.TrimSpace(model) {
			return nil, fmt.Errorf("invalid model id: %q", model)
		}
		spec.Provider = strings.TrimSpace(spec.Provider)
		if spec.Provider == "" {
			return nil, fmt.Errorf("model %s: provider is required", model)
		}
		spec.UpstreamModel = strings.TrimSpace(spec.UpstreamModel)
		if spec.UpstreamModel == "" {
			spec.UpstreamModel = model
		}
		spec.RequestProfile = strings.TrimSpace(spec.RequestProfile)
		if spec.RequestProfile == "" {
			spec.RequestProfile = "openai"
		}
		if spec.ContextWindow <= 0 {
			return nil, fmt.Errorf("model %s: context_window must be greater than zero", model)
		}
		if spec.MaxOutputTokens <= 0 {
			return nil, fmt.Errorf("model %s: max_output_tokens must be greater than zero", model)
		}
		if spec.MaxOutputTokens >= spec.ContextWindow {
			return nil, fmt.Errorf("model %s: max_output_tokens must be less than context_window", model)
		}
		spec.Tokenizer = strings.TrimSpace(spec.Tokenizer)
		if spec.Tokenizer == "" {
			return nil, fmt.Errorf("model %s: tokenizer is required", model)
		}
		if err := validateThinking(model, &spec.Thinking); err != nil {
			return nil, err
		}
		if spec.Thinking.Budget && spec.RequestProfile != "modelscope_qwen" {
			return nil, fmt.Errorf("model %s: thinking.budget is only supported by request_profile modelscope_qwen", model)
		}
		models[model] = spec
	}
	return models, nil
}

// validateThinking 校验思考能力声明，避免运行时才发现配置自相矛盾。
func validateThinking(model string, thinking *ThinkingConfig) error {
	thinking.DefaultEffort = strings.TrimSpace(thinking.DefaultEffort)
	if !thinking.Supported {
		if thinking.DefaultEffort != "" || len(thinking.SupportedEfforts) > 0 || thinking.Budget || thinking.AllowDisable != nil {
			return fmt.Errorf("model %s: thinking is disabled but has thinking settings", model)
		}
		return nil
	}
	if len(thinking.SupportedEfforts) == 0 {
		return fmt.Errorf("model %s: supported_efforts is required when thinking is supported", model)
	}
	seen := make(map[string]bool, len(thinking.SupportedEfforts))
	for i, effort := range thinking.SupportedEfforts {
		effort = strings.TrimSpace(effort)
		if !thinkingEfforts[effort] {
			return fmt.Errorf("model %s: unsupported reasoning_effort %q", model, effort)
		}
		if seen[effort] {
			return fmt.Errorf("model %s: duplicate reasoning_effort %q", model, effort)
		}
		seen[effort] = true
		thinking.SupportedEfforts[i] = effort
	}
	if thinking.DefaultEffort != "" && !seen[thinking.DefaultEffort] {
		return fmt.Errorf("model %s: default_effort %q is not in supported_efforts", model, thinking.DefaultEffort)
	}
	if thinking.AllowsDisable() && !seen["none"] {
		return fmt.Errorf("model %s: allow_disable=true requires supported_efforts to contain none", model)
	}
	if !thinking.AllowsDisable() && seen["none"] {
		return fmt.Errorf("model %s: allow_disable=false conflicts with supported_efforts containing none", model)
	}
	if !thinking.AllowsDisable() && thinking.DefaultEffort == "" {
		return fmt.Errorf("model %s: default_effort is required when thinking cannot be disabled", model)
	}
	return nil
}

// SupportsEffort 判断模型声明的思考强度是否可用。
func (t ThinkingConfig) SupportsEffort(effort string) bool {
	for _, supported := range t.SupportedEfforts {
		if supported == effort {
			return true
		}
	}
	return false
}
