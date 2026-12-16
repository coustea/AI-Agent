package token

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

// NewService 使用启动时加载的模型规格构建 Token 服务。
func NewService(models map[string]config.ModelSpec) *Service {
	copied := make(map[string]config.ModelSpec, len(models))
	for model, spec := range models {
		copied[model] = spec
	}
	return &Service{models: copied}
}

// Spec 返回指定模型的规格配置，未知模型明确返回 ErrModelNotFound。
func (s *Service) Spec(model string) (config.ModelSpec, error) {
	model = strings.TrimSpace(model)
	spec, ok := s.models[model]
	if !ok {
		return config.ModelSpec{}, fmt.Errorf("%w: %s", ErrModelNotFound, model)
	}
	return spec, nil
}

// Models 返回全部模型规格的副本，供启动日志或其他只读查询使用。
func (s *Service) Models() map[string]config.ModelSpec {
	copied := make(map[string]config.ModelSpec, len(s.models))
	for model, spec := range s.models {
		copied[model] = spec
	}
	return copied
}

// Tokenize 估算消息与工具定义的输入 Token，并附带模型规格与逐条消息结果。
func (s *Service) Tokenize(req TokenizeRequest) (TokenizeResult, error) {
	model := strings.TrimSpace(req.Model)
	spec, err := s.Spec(model)
	if err != nil {
		return TokenizeResult{}, err
	}
	tk, err := resolveTokenizer(spec.Tokenizer)
	if err != nil {
		return TokenizeResult{}, err
	}

	messageTokens := make([]int, 0, len(req.Messages))
	total := 0
	images := 0
	mediaTokens := 0
	for _, raw := range req.Messages {
		count, media, imageCount, err := countMessage(tk, spec, raw)
		if err != nil {
			return TokenizeResult{}, err
		}
		messageTokens = append(messageTokens, count)
		total += count
		mediaTokens += media
		images += imageCount
	}

	toolTokens := 0
	for _, raw := range req.Tools {
		canonical, err := canonicalJSON(raw)
		if err != nil {
			return TokenizeResult{}, fmt.Errorf("%w: invalid tool definition", ErrInvalidRequest)
		}
		toolTokens += tk.CountText(canonical)
	}
	total += toolTokens

	method := tk.Name()
	if mediaTokens > 0 {
		method += "+fixed_media"
	}
	return TokenizeResult{
		Model:            model,
		InputTokens:      total,
		ContextWindow:    spec.ContextWindow,
		MaxOutputTokens:  spec.MaxOutputTokens,
		Tokenizer:        spec.Tokenizer,
		Estimated:        tk.Estimated(),
		EstimationMethod: method,
		MessageTokens:    messageTokens,
		ToolTokens:       toolTokens,
		Media: MediaInfo{
			Images: images,
			Tokens: mediaTokens,
			Exact:  false,
		},
	}, nil
}

// CountText 使用模型对应的 Tokenizer 估算一段纯文本。
func (s *Service) CountText(model, text string) (int, error) {
	spec, err := s.Spec(model)
	if err != nil {
		return 0, err
	}
	tk, err := resolveTokenizer(spec.Tokenizer)
	if err != nil {
		return 0, err
	}
	return tk.CountText(text), nil
}

// EstimateOutput 估算一次模型输出（正文、推理文本与工具调用）的 Token 数。
func (s *Service) EstimateOutput(model, content, reasoning, toolCalls string) (int, error) {
	spec, err := s.Spec(model)
	if err != nil {
		return 0, err
	}
	tk, err := resolveTokenizer(spec.Tokenizer)
	if err != nil {
		return 0, err
	}
	total := messageOverheadTokens + tk.CountText("assistant")
	total += tk.CountText(content)
	if reasoning != "" {
		total += tk.CountText(reasoning)
	}
	if toolCalls != "" {
		total += tk.CountText(toolCalls)
	}
	return total, nil
}

// EstimationMethod 返回模型对应的估算方式名称，用于 usage 记录中的来源说明。
func (s *Service) EstimationMethod(model string) string {
	spec, err := s.Spec(model)
	if err != nil {
		return ""
	}
	if _, err := resolveTokenizer(spec.Tokenizer); err != nil {
		return ""
	}
	return spec.Tokenizer
}

func countMessage(tk Tokenizer, spec config.ModelSpec, raw json.RawMessage) (int, int, int, error) {
	var message map[string]json.RawMessage
	if err := json.Unmarshal(raw, &message); err != nil {
		return 0, 0, 0, fmt.Errorf("%w: invalid message", ErrInvalidRequest)
	}
	total := messageOverheadTokens
	role := jsonString(message["role"])
	name := jsonString(message["name"])
	total += tk.CountText(role + " " + name)

	contentTokens, mediaTokens, images, err := countContent(tk, spec, message["content"])
	if err != nil {
		return 0, 0, 0, err
	}
	total += contentTokens

	if rawToolCalls, ok := message["tool_calls"]; ok && len(bytes.TrimSpace(rawToolCalls)) > 0 && string(bytes.TrimSpace(rawToolCalls)) != "null" {
		canonical, err := canonicalJSON(rawToolCalls)
		if err != nil {
			return 0, 0, 0, fmt.Errorf("%w: invalid tool_calls", ErrInvalidRequest)
		}
		total += tk.CountText(canonical)
	}
	for _, key := range []string{"tool_call_id", "reasoning_content", "reasoning", "function_call", "refusal"} {
		if value, ok := message[key]; ok && len(bytes.TrimSpace(value)) > 0 && string(bytes.TrimSpace(value)) != "null" {
			if text, isString := jsonStringValue(value); isString {
				total += tk.CountText(text)
			} else {
				canonical, err := canonicalJSON(value)
				if err != nil {
					return 0, 0, 0, fmt.Errorf("%w: invalid message field %s", ErrInvalidRequest, key)
				}
				total += tk.CountText(canonical)
			}
		}
	}
	return total, mediaTokens, images, nil
}

func countContent(tk Tokenizer, spec config.ModelSpec, raw json.RawMessage) (int, int, int, error) {
	if len(bytes.TrimSpace(raw)) == 0 || string(bytes.TrimSpace(raw)) == "null" {
		return 0, 0, 0, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return 0, 0, 0, fmt.Errorf("%w: invalid message content", ErrInvalidRequest)
	}
	switch content := value.(type) {
	case string:
		return tk.CountText(content), 0, 0, nil
	case []any:
		total := 0
		mediaTokens := 0
		images := 0
		var text strings.Builder
		for _, item := range content {
			switch block := item.(type) {
			case string:
				text.WriteString(block)
			case map[string]any:
				kind := stringValue(block["type"])
				switch kind {
				case "image", "image_url", "input_image":
					if !spec.SupportsVision {
						return 0, 0, 0, fmt.Errorf("%w: image", ErrUnsupportedMedia)
					}
					images++
					mediaTokens += imageEstimateTokens
					total += imageEstimateTokens
				case "audio", "input_audio", "video":
					return 0, 0, 0, fmt.Errorf("%w: %s", ErrUnsupportedMedia, kind)
				case "text", "input_text", "output_text":
					text.WriteString(stringValue(block["text"]))
				default:
					cleaned := make(map[string]any, len(block))
					for key, val := range block {
						if key == "extras" {
							continue
						}
						cleaned[key] = val
					}
					data, err := json.Marshal(cleaned)
					if err != nil {
						return 0, 0, 0, fmt.Errorf("%w: invalid content block", ErrInvalidRequest)
					}
					total += tk.CountText(string(data))
				}
			default:
				data, err := json.Marshal(block)
				if err != nil {
					return 0, 0, 0, fmt.Errorf("%w: invalid content block", ErrInvalidRequest)
				}
				total += tk.CountText(string(data))
			}
		}
		total += tk.CountText(text.String())
		return total, mediaTokens, images, nil
	default:
		data, err := json.Marshal(content)
		if err != nil {
			return 0, 0, 0, fmt.Errorf("%w: invalid message content", ErrInvalidRequest)
		}
		return tk.CountText(string(data)), 0, 0, nil
	}
}

func canonicalJSON(raw json.RawMessage) (string, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return "", err
	}
	data, err := json.Marshal(value)
	if err != nil {
		return "", err
	}
	return string(data), nil
}

func jsonString(raw json.RawMessage) string {
	value, ok := jsonStringValue(raw)
	if !ok {
		return ""
	}
	return value
}

func jsonStringValue(raw json.RawMessage) (string, bool) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return "", false
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return "", false
	}
	return value, true
}

func stringValue(value any) string {
	text, _ := value.(string)
	return text
}
