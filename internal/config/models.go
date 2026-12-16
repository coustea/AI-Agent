// models.go 定义模型能力规格配置，并加载以模型 ID 为键的 JSON 规格表。
package config

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
)

// ModelSpec 描述单个模型的客观能力规格，与供应商连接配置 provider.json 分离。
type ModelSpec struct {
	Provider        string `json:"provider"`
	ContextWindow   int    `json:"context_window"`
	MaxOutputTokens int    `json:"max_output_tokens"`
	Tokenizer       string `json:"tokenizer"`
	SupportsVision  bool   `json:"supports_vision"`
	SupportsTools   bool   `json:"supports_tools"`
}

// LoadModels 读取模型规格 JSON 文件并校验必填能力字段。
// 模型 ID 必须非空且无首尾空白，规格中的供应商名称由 ValidateModelProviders 另行校验。
func LoadModels(path string) (map[string]ModelSpec, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read model config: %w", err)
	}
	var models map[string]ModelSpec
	if err := json.Unmarshal(data, &models); err != nil {
		return nil, fmt.Errorf("decode model config: %w", err)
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
		models[model] = spec
	}
	return models, nil
}

// ValidateModelProviders 确认每个模型引用的供应商都已配置连接信息。
func ValidateModelProviders(models map[string]ModelSpec, providers map[string]Provider) error {
	for model, spec := range models {
		if _, ok := providers[spec.Provider]; !ok {
			return fmt.Errorf("model %s references unknown provider %q", model, spec.Provider)
		}
	}
	return nil
}
