// chat.go 定义网关公开的聊天请求结构体与厂商无关的请求编译骨架。
// ChatRequest 保留调用方可传入的全部请求参数；各厂商只在其厂商文件中追加自己的 reasoning 字段，
// 避免厂商协议差异扩散到 handler 与 service。
package provider

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

// reasoningModes 是网关支持的规范思考档位；旧伪档位和任意字符串一律拒绝。
var reasoningModes = []string{"off", "low", "high", "max"}

// validReasoningMode 判断请求的 reasoning 是否属于规范档位。
func validReasoningMode(mode string) bool {
	return slices.Contains(reasoningModes, mode)
}

// ChatRequest 是网关公开且唯一的聊天请求，所有回答模型共享同一字段集合。
type ChatRequest struct {
	Model           string            `json:"model,omitempty"`
	Messages        []json.RawMessage `json:"messages"`
	Stream          bool              `json:"stream,omitempty"`
	Tools           []json.RawMessage `json:"tools,omitempty"`
	ToolChoice      json.RawMessage   `json:"tool_choice,omitempty"`
	MaxOutputTokens *int              `json:"max_output_tokens,omitempty"`
	Temperature     *float64          `json:"temperature,omitempty"`
	TopP            *float64          `json:"top_p,omitempty"`
	Reasoning       string            `json:"reasoning,omitempty"`
}

// BaseCompile 校验统一请求并生成厂商无关的 OpenAI 兼容请求体骨架。
// 校验范围：reasoning 必填且为规范档位、非视觉模型拒绝图片输入、max_output_tokens 必须为正数。
// 生成的 body 已包含 model（公开模型 ID 即上游模型名）、messages、stream、max_tokens（取模型上限与请求值的较小者）、
// 夹逼后的 temperature/top_p 及非空时的 tools/tool_choice；不包含任何厂商 reasoning 字段。
func BaseCompile(spec config.ModelSpec, req *ChatRequest) (map[string]any, error) {
	if req == nil {
		return nil, fmt.Errorf("chat request is required")
	}
	if strings.TrimSpace(req.Reasoning) == "" {
		return nil, fmt.Errorf("reasoning is required")
	}
	if !validReasoningMode(req.Reasoning) {
		return nil, fmt.Errorf("unsupported reasoning mode %q", req.Reasoning)
	}
	// 视觉门禁在转发前拒绝图片输入，避免把不支持的媒体发给上游产生计费或无效调用。
	if !spec.Vision && containsImage(req.Messages) {
		return nil, fmt.Errorf("model does not support image input")
	}
	if req.MaxOutputTokens != nil && *req.MaxOutputTokens <= 0 {
		return nil, fmt.Errorf("max_output_tokens must be positive")
	}

	body := map[string]any{
		"model":    spec.ID,
		"messages": req.Messages,
		"stream":   req.Stream,
	}
	// 输出上限不会超过模型声明的最大值，允许调用方在模型上限内进一步收紧。
	limit := spec.MaxOutputTokens
	if req.MaxOutputTokens != nil && *req.MaxOutputTokens < limit {
		limit = *req.MaxOutputTokens
	}
	body["max_tokens"] = limit
	if req.Temperature != nil {
		body["temperature"] = clamp(*req.Temperature, 0, 2)
	}
	if req.TopP != nil {
		body["top_p"] = clamp(*req.TopP, 0, 1)
	}
	if len(req.Tools) > 0 {
		body["tools"] = req.Tools
		if hasToolChoice(req.ToolChoice) {
			body["tool_choice"] = req.ToolChoice
		}
	}
	return body, nil
}

// EncodeBody 将厂商补全后的请求体编码为 JSON 字节。
func EncodeBody(body map[string]any) ([]byte, error) {
	encoded, err := json.Marshal(body)
	if err != nil {
		return nil, fmt.Errorf("encode upstream request: %w", err)
	}
	return encoded, nil
}

// clamp 将采样参数限制在 [minimum, maximum] 闭区间内。
func clamp(value, minimum, maximum float64) float64 {
	if value < minimum {
		return minimum
	}
	if value > maximum {
		return maximum
	}
	return value
}

// hasToolChoice 判断原始 tool_choice 是否为非 null 的显式取值。
func hasToolChoice(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) > 0 && string(trimmed) != "null"
}

// containsImage 检查标准消息内容中是否含有图片块。
func containsImage(messages []json.RawMessage) bool {
	for _, raw := range messages {
		var message map[string]any
		if json.Unmarshal(raw, &message) != nil {
			continue
		}
		content, ok := message["content"].([]any)
		if !ok {
			continue
		}
		for _, part := range content {
			item, ok := part.(map[string]any)
			if !ok {
				continue
			}
			switch item["type"] {
			case "image", "image_url", "input_image":
				return true
			}
		}
	}
	return false
}
