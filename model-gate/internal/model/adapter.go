// adapter.go 把统一的 Chat Completions 请求转换为模型声明的上游协议。
// 思考、输出上限与流式 Usage 开关都在这里转换；不再按 Provider 或模型名猜协议。
package model

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

// errUnsupportedProfile 表示模型声明了适配器不认识的请求协议，属于服务端配置错误。
var errUnsupportedProfile = errors.New("unsupported request_profile")

const (
	profileOpenAI         = "openai"
	profileNemotron       = "nemotron"
	profileMinimax        = "minimax"
	profileModelScopeQwen = "modelscope_qwen"
	profileLlamaCppQwen   = "llamacpp_qwen"
)

// knownProfiles 是实际存在的请求协议集合；新增模型协议时才扩展这里。
var knownProfiles = map[string]bool{
	profileOpenAI:         true,
	profileNemotron:       true,
	profileMinimax:        true,
	profileModelScopeQwen: true,
	profileLlamaCppQwen:   true,
}

// validateRequestProfile 校验模型声明的请求协议；空值表示默认 openai。
func validateRequestProfile(profile string) error {
	profile = strings.TrimSpace(profile)
	if profile == "" || knownProfiles[profile] {
		return nil
	}
	return fmt.Errorf("%w %q", errUnsupportedProfile, profile)
}

// requestProfile 返回模型的有效协议名称。
func requestProfile(spec config.ModelSpec) (string, error) {
	profile := strings.TrimSpace(spec.RequestProfile)
	if profile == "" {
		return profileOpenAI, nil
	}
	if err := validateRequestProfile(profile); err != nil {
		return "", err
	}
	return profile, nil
}

// AdaptRequest 改写发往上游的请求：收敛输出上限、转换思考参数并开启流式 Usage 汇总。
func AdaptRequest(fields map[string]json.RawMessage, spec config.ModelSpec, stream bool) error {
	profile, err := requestProfile(spec)
	if err != nil {
		return err
	}
	if err := normalizeOutputLimit(fields, spec); err != nil {
		return err
	}
	if stream {
		if err := enableStreamUsage(fields); err != nil {
			return err
		}
	}
	return adaptThinking(fields, spec, profile)
}

// normalizeOutputLimit 在未指定输出上限时注入模型默认值，并拒绝非法值或超过模型上限的值。
func normalizeOutputLimit(fields map[string]json.RawMessage, spec config.ModelSpec) error {
	hasLimit := false
	for _, key := range []string{"max_tokens", "max_completion_tokens"} {
		raw, ok := fields[key]
		if !ok {
			continue
		}
		hasLimit = true
		var value int
		if err := json.Unmarshal(raw, &value); err != nil || value <= 0 {
			return fmt.Errorf("%s must be a positive integer", key)
		}
		if value > spec.MaxOutputTokens {
			return fmt.Errorf("%s exceeds model max_output_tokens %d", key, spec.MaxOutputTokens)
		}
	}
	if !hasLimit {
		fields["max_tokens"] = json.RawMessage(strconv.Itoa(spec.MaxOutputTokens))
	}
	return nil
}

// enableStreamUsage 确保流式请求携带 include_usage，以便供应商返回最终
// Usage。stream_options 必须是对象（null 视为缺省），不能被静默覆盖成空对象。
func enableStreamUsage(fields map[string]json.RawMessage) error {
	options := make(map[string]json.RawMessage)
	if raw, ok := fields["stream_options"]; ok && string(bytes.TrimSpace(raw)) != "null" {
		if err := json.Unmarshal(raw, &options); err != nil || options == nil {
			return fmt.Errorf("stream_options must be an object")
		}
	}
	if string(bytes.TrimSpace(options["include_usage"])) == "true" {
		return nil
	}
	options["include_usage"] = json.RawMessage("true")
	encoded, err := json.Marshal(options)
	if err != nil {
		return fmt.Errorf("encode stream_options: %w", err)
	}
	fields["stream_options"] = encoded
	return nil
}

// adaptThinking 校验统一思考参数，并按模型声明的请求协议写入上游字段。
func adaptThinking(fields map[string]json.RawMessage, spec config.ModelSpec, profile string) error {
	if _, ok := fields["modelgate_thinking"]; ok {
		return fmt.Errorf("modelgate_thinking is not supported; use reasoning_effort")
	}
	rawEffort, hasEffort := fields["reasoning_effort"]
	effort := ""
	if hasEffort {
		if !spec.Thinking.Supported {
			return fmt.Errorf("reasoning_effort is not supported for this model")
		}
		if err := json.Unmarshal(rawEffort, &effort); err != nil {
			return fmt.Errorf("reasoning_effort must be a string")
		}
		effort = strings.TrimSpace(effort)
		if effort == "" {
			return fmt.Errorf("reasoning_effort must not be empty")
		}
	} else if spec.Thinking.Supported {
		effort = spec.Thinking.DefaultEffort
	}
	if effort != "" {
		if !spec.Thinking.SupportsEffort(effort) {
			return fmt.Errorf("unsupported reasoning_effort %q for this model", effort)
		}
		if effort == "none" && !spec.Thinking.AllowsDisable() {
			return fmt.Errorf("reasoning_effort cannot be disabled for this model")
		}
	}
	if !spec.Thinking.Supported {
		return nil
	}
	// 统一字段只用于网关判断，向上游只写模型协议要求的字段。
	delete(fields, "reasoning_effort")
	if effort == "" {
		return nil
	}
	switch profile {
	case profileOpenAI:
		fields["reasoning_effort"] = mustJSONString(effort)
	case profileNemotron:
		kwargs, err := templateKwargs(fields)
		if err != nil {
			return err
		}
		kwargs["enable_thinking"] = json.RawMessage(strconv.FormatBool(effort != "none"))
		if err := setTemplateKwargs(fields, kwargs); err != nil {
			return err
		}
		fields["reasoning_effort"] = mustJSONString(effort)
	case profileMinimax:
		kwargs, err := templateKwargs(fields)
		if err != nil {
			return err
		}
		if effort == "none" {
			kwargs["thinking_mode"] = json.RawMessage(`"disabled"`)
			delete(kwargs, "reasoning_effort")
		} else {
			kwargs["thinking_mode"] = json.RawMessage(`"enabled"`)
			kwargs["reasoning_effort"] = mustJSONString(effort)
		}
		if err := setTemplateKwargs(fields, kwargs); err != nil {
			return err
		}
	case profileModelScopeQwen:
		enabled := effort != "none"
		fields["enable_thinking"] = json.RawMessage(strconv.FormatBool(enabled))
		if spec.Thinking.Budget && enabled {
			fields["thinking_budget"] = json.RawMessage(strconv.Itoa(thinkingBudget(effort, outputLimit(fields, spec))))
		} else {
			delete(fields, "thinking_budget")
		}
	case profileLlamaCppQwen:
		kwargs, err := templateKwargs(fields)
		if err != nil {
			return err
		}
		kwargs["enable_thinking"] = json.RawMessage(strconv.FormatBool(effort != "none"))
		if effort == "none" {
			delete(kwargs, "reasoning_effort")
		} else {
			kwargs["reasoning_effort"] = mustJSONString(effort)
		}
		if err := setTemplateKwargs(fields, kwargs); err != nil {
			return err
		}
	default:
		return fmt.Errorf("%w %q", errUnsupportedProfile, profile)
	}
	return nil
}

// templateKwargs 读取并复制 chat_template_kwargs，非对象值明确报错。
func templateKwargs(fields map[string]json.RawMessage) (map[string]json.RawMessage, error) {
	kwargs := make(map[string]json.RawMessage)
	raw, ok := fields["chat_template_kwargs"]
	if !ok {
		return kwargs, nil
	}
	if err := json.Unmarshal(raw, &kwargs); err != nil {
		return nil, fmt.Errorf("chat_template_kwargs must be an object")
	}
	if kwargs == nil {
		kwargs = make(map[string]json.RawMessage)
	}
	return kwargs, nil
}

// setTemplateKwargs 把 chat_template_kwargs 写回请求字段。
func setTemplateKwargs(fields map[string]json.RawMessage, kwargs map[string]json.RawMessage) error {
	encoded, err := json.Marshal(kwargs)
	if err != nil {
		return fmt.Errorf("encode chat_template_kwargs: %w", err)
	}
	fields["chat_template_kwargs"] = encoded
	return nil
}

// mustJSONString 把字符串编码为 JSON 字面量；字符串编码不会失败。
func mustJSONString(value string) json.RawMessage {
	encoded, _ := json.Marshal(value)
	return encoded
}

// outputLimit 返回本次请求实际允许的输出上限，优先读取已规范化的 token 字段。
func outputLimit(fields map[string]json.RawMessage, spec config.ModelSpec) int {
	for _, key := range []string{"max_tokens", "max_completion_tokens"} {
		raw, ok := fields[key]
		if !ok {
			continue
		}
		var value int
		if err := json.Unmarshal(raw, &value); err == nil && value > 0 {
			return value
		}
	}
	return spec.MaxOutputTokens
}

// thinkingBudget 按思考强度比例从输出上限推导预算，并保留最小可用值。
func thinkingBudget(effort string, limit int) int {
	ratio := map[string]float64{
		"minimal": 0.05, "low": 0.10, "medium": 0.25, "high": 0.50, "xhigh": 0.80,
	}[effort]
	if ratio == 0 {
		return 0
	}
	budget := int(float64(limit) * ratio)
	if budget < 128 {
		budget = 128
	}
	if budget > limit {
		budget = limit
	}
	return budget
}
