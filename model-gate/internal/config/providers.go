// providers.go 定义 provider.json 的厂商连接配置与 model.json 的模型清单，
// 并负责严格 JSON 解码、环境变量展开、URL 校验与启动不变量校验。
// provider.json 仅保存厂商名到 {base_url, api_key} 的映射；model.json 仅保存模型目录与能力窗口。
package config

import (
	"fmt"
	"net/url"
	"sort"
	"strings"
)

// ProviderConfig 对应 provider.json 的单个厂商条目：连接地址与可选 API Key（空字符串允许用于无鉴权的本地端点）。
type ProviderConfig struct {
	BaseURL string `json:"base_url"`
	APIKey  string `json:"api_key"`
}

// ModelSpec 既是 model.json 的模型叶子结构也是运行期模型规格：
// 文件只声明 vision/context/output，ID 与 Provider 由所在 map 的键在规范化阶段填充；
// 公开模型 ID 同时就是发往上游的 model 字段，不设额外别名层。
type ModelSpec struct {
	ID              string `json:"-"`
	Provider        string `json:"-"`
	Vision          bool   `json:"vision"`
	ContextWindow   int    `json:"context"`
	MaxOutputTokens int    `json:"output"`
}

// ModelRegistry 是 model.json 校验并展开后的模型注册表。
type ModelRegistry struct {
	Default string
	Models  []ModelSpec
}

// ProviderNames 返回注册表内声明的全部厂商名（去重并排序）。
func (r *ModelRegistry) ProviderNames() []string {
	if r == nil {
		return nil
	}
	seen := make(map[string]bool)
	names := make([]string, 0)
	for _, model := range r.Models {
		if !seen[model.Provider] {
			seen[model.Provider] = true
			names = append(names, model.Provider)
		}
	}
	sort.Strings(names)
	return names
}

// modelFile 对应 model.json 的磁盘结构，通过严格解码拒绝未知或旧字段。
type modelFile struct {
	Default   string                          `json:"default"`
	Providers map[string]map[string]ModelSpec `json:"providers"`
}

// LoadProviders 读取 provider.json（厂商名 -> {base_url, api_key}），规范化并校验厂商名称。
// active 是 model.json 实际引用的活跃厂商集合，必须非空；仅对集合内厂商校验 base_url 并展开 api_key
// 环境变量引用，避免闲置渠道阻断启动。api_key 允许为空字符串（本地无鉴权端点）；错误绝不回显密钥内容。
// JSON 严格解码保留 map key 原始大小写，厂商名仅做首尾空白归一化。
func LoadProviders(path string, active []string) (map[string]ProviderConfig, error) {
	var raw map[string]ProviderConfig
	if err := decodeJSONFile(path, &raw); err != nil {
		return nil, fmt.Errorf("load providers: %w", err)
	}
	activeSet := make(map[string]bool, len(active))
	for _, name := range active {
		// 空白项不构成活跃厂商；调用方传入的空名不会被静默当作匹配项。
		if trimmed := strings.TrimSpace(name); trimmed != "" {
			activeSet[trimmed] = true
		}
	}
	if len(activeSet) == 0 {
		// 没有活跃厂商说明模型目录为空或装配错误，拒绝返回空映射掩盖问题。
		return nil, fmt.Errorf("at least one active provider is required")
	}
	seen := make(map[string]bool, len(raw))
	resolved := make(map[string]ProviderConfig, len(raw))
	for rawName, entry := range raw {
		name, err := trimmedRequired("provider name", rawName)
		if err != nil {
			return nil, err
		}
		if seen[name] {
			return nil, fmt.Errorf("provider name %q is duplicated", name)
		}
		seen[name] = true
		if !activeSet[name] {
			continue
		}
		rawBaseURL, err := resolveEnv("provider "+name+" base_url", entry.BaseURL)
		if err != nil {
			return nil, err
		}
		baseURL, err := validateBaseURL(rawBaseURL)
		if err != nil {
			return nil, fmt.Errorf("provider %s: %w", name, err)
		}
		apiKey, err := resolveEnv("provider "+name+" api_key", entry.APIKey)
		if err != nil {
			return nil, err
		}
		resolved[name] = ProviderConfig{
			BaseURL: baseURL,
			APIKey:  apiKey,
		}
	}
	return resolved, nil
}

// LoadModels 严格读取 model.json 并校验全部启动不变量。
func LoadModels(path string) (*ModelRegistry, error) {
	var file modelFile
	if err := decodeJSONFile(path, &file); err != nil {
		return nil, fmt.Errorf("load model config: %w", err)
	}
	return normalizeModels(&file)
}

// normalizeModels 校验并按 (Provider, ID) 确定性排序扁平厂商分组为 ModelRegistry。
// 厂商名与模型 ID 均去首尾空白；重复模型 ID 跨厂商拒绝，模型 ID 直接作为上游 model 字段。
func normalizeModels(file *modelFile) (*ModelRegistry, error) {
	seenProviders := make(map[string]bool, len(file.Providers))
	seenModels := make(map[string]bool)
	var models []ModelSpec

	for rawProvider, group := range file.Providers {
		providerName, err := trimmedRequired("provider name", rawProvider)
		if err != nil {
			return nil, err
		}
		if seenProviders[providerName] {
			return nil, fmt.Errorf("provider name %q is duplicated", providerName)
		}
		seenProviders[providerName] = true
		if len(group) == 0 {
			return nil, fmt.Errorf("provider %s must declare at least one model", providerName)
		}
		for rawID, spec := range group {
			id := strings.TrimSpace(rawID)
			if id == "" || seenModels[id] {
				return nil, fmt.Errorf("model id %q is invalid or duplicated", id)
			}
			seenModels[id] = true

			// ID 与 Provider 来自 config map 的键，叶子结构只承载每个模型自己的参数。
			spec.ID = id
			spec.Provider = providerName
			if err := validateModelSpec(spec); err != nil {
				return nil, err
			}
			models = append(models, spec)
		}
	}

	if len(models) == 0 {
		return nil, fmt.Errorf("at least one chat model is required")
	}

	defaultModel := strings.TrimSpace(file.Default)
	if defaultModel == "" || !seenModels[defaultModel] {
		return nil, fmt.Errorf("default model %q is not registered", defaultModel)
	}

	sort.Slice(models, func(i, j int) bool {
		if models[i].Provider != models[j].Provider {
			return models[i].Provider < models[j].Provider
		}
		return models[i].ID < models[j].ID
	})

	return &ModelRegistry{
		Default: defaultModel,
		Models:  models,
	}, nil
}

// validateModelSpec 校验 ModelSpec 的必需字段与窗口/输出上限关系，仅供配置加载入口使用。
func validateModelSpec(spec ModelSpec) error {
	id := strings.TrimSpace(spec.ID)
	if id == "" {
		return fmt.Errorf("model id is required")
	}
	if strings.TrimSpace(spec.Provider) == "" {
		return fmt.Errorf("model %s: provider is required", id)
	}
	if spec.ContextWindow <= 0 || spec.MaxOutputTokens <= 0 || spec.MaxOutputTokens >= spec.ContextWindow {
		return fmt.Errorf("model %s has invalid context or output limit", id)
	}
	return nil
}

// validateBaseURL 校验厂商基础地址必须是带 Host 的 http/https URL。
func validateBaseURL(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", fmt.Errorf("base_url is required")
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		return "", fmt.Errorf("invalid base_url: %w", err)
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		return "", fmt.Errorf("invalid base_url")
	}
	return trimmed, nil
}
