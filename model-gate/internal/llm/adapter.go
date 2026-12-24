// adapter.go 定义调用方唯一使用的聊天请求，并按目标模型自身参数编译为 OpenAI 请求。
// 参数位置与映射直接来自模型规格；本文件不按供应商或模型名分支，也不接受任意字段透传。
// 本层只做请求校验、能力门禁与参数编译，不解析模型、不校验输入预算、也不发起上游调用。
package llm

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

// ChatRequest 是网关公开且唯一的聊天请求，所有模型使用同一字段集合。
// Model 是调用方选择的公开模型名，由服务层解析；CompileRequest 只写 target.UpstreamModel，不直接透传该字段。
// 指针控制字段用于区分未提供与显式零值；Messages、Tools 与 ToolChoice 保持原始 JSON 块，不在解码层绑定供应商私有结构。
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

// CompileRequest 把统一请求和目标模型规格编译为标准 OpenAI 请求体字节。
// reasoning 必填且必须在目标模型配置中显式映射；缺少的可选采样控制省略，未知或缺失思考模式、
// 必需能力缺失与非法输出上限都在出站前拒绝，不把上游缺参或默认思考策略暴露给调用方。
// 输入预算由 ModelService 直接读取统一 ChatRequest 的上下文片段估算，不在本层重复解码。
// request 必须非 nil，target 为服务层已解析的模型规格，字段决定参数路径与范围；本函数不解析模型名、
// 不调用上游，也不修改输入切片。返回编码后的请求体；思考/能力校验、非正输出上限或 JSON 编码失败时返回错误。
func CompileRequest(request *ChatRequest, target Target) ([]byte, error) {
	// 先校验统一思考模式：缺失、未知或模型未声明模式都不能继续转发，避免上游按默认策略自行开启思考。
	reasoningFields, err := validateReasoning(request, target)
	if err != nil {
		return nil, err
	}
	// 先做能力门禁，确保请求依赖但模型未声明的工具或图片能力不会进入上游请求体。
	if err := validateCapabilities(request, target); err != nil {
		return nil, err
	}
	// 指针区分省略与显式值：显式传入 0 或负数属于无效请求，不能静默按省略处理。
	if request.MaxOutputTokens != nil && *request.MaxOutputTokens <= 0 {
		return nil, fmt.Errorf("max_output_tokens must be positive")
	}
	// 只从固定白名单构造上游对象；model 使用服务层解析后的上游模型名，绝不透传未声明的客户端字段或私有参数。
	body := map[string]any{
		"model":    target.UpstreamModel,
		"messages": request.Messages,
		"stream":   request.Stream,
	}
	if target.OutputLimitField != "" {
		// 输出上限取模型限制与客户端请求的较小值，既按模型指定字段落位，也禁止客户端突破模型最大输出限制。
		limit := target.MaxOutputTokens
		if request.MaxOutputTokens != nil && *request.MaxOutputTokens < limit {
			limit = *request.MaxOutputTokens
		}
		setPath(body, target.OutputLimitField, limit)
	}
	// 采样控制只有在请求提供且模型声明范围时才写入，并夹逼到声明范围；未声明视为模型不支持该可选控制而省略。
	if request.Temperature != nil && target.Temperature != nil {
		setPath(body, "temperature", clamp(*request.Temperature, target.Temperature.Min, target.Temperature.Max))
	}
	if request.TopP != nil && target.TopP != nil {
		setPath(body, "top_p", clamp(*request.TopP, target.TopP.Min, target.TopP.Max))
	}
	// 路径与常量来自受信任模型配置；validateReasoning 已保证模式存在且映射非空，这里直接展开全部字段。
	for path, value := range reasoningFields {
		setPath(body, path, value)
	}
	if len(request.Tools) > 0 {
		// 工具定义保持调用方原始 JSON 结构，本层不做字段重塑；没有工具时整个字段省略。
		body["tools"] = request.Tools
		// tool_choice 只有与 tools 同时存在才有协议语义；单独传入时忽略，不制造上游缺参。
		if hasToolChoice(request.ToolChoice) {
			body["tool_choice"] = request.ToolChoice
		}
	}
	if request.Stream && target.StreamUsage {
		// 仅在流式请求且模型声明支持时要求上游附带 usage，避免非流式或未声明模型收到不兼容字段。
		setPath(body, "stream_options.include_usage", true)
	}
	encoded, err := json.Marshal(body)
	if err != nil {
		// 编码在发起上游调用前完成；失败直接返回包装错误，由服务层映射为请求错误。
		return nil, fmt.Errorf("encode upstream request: %w", err)
	}
	return encoded, nil
}

// validateReasoning 校验请求显式携带规范思考模式，并返回目标模型配置的上游字段映射。
// 缺失、未知模式或模型未声明映射时返回错误；调用方必须在编译与请求上游前终止，不能省略字段让上游自行决定思考。
func validateReasoning(request *ChatRequest, target Target) (map[string]any, error) {
	if strings.TrimSpace(request.Reasoning) == "" {
		return nil, fmt.Errorf("reasoning is required")
	}
	if !config.ValidReasoningMode(request.Reasoning) {
		return nil, fmt.Errorf("unsupported reasoning mode %q", request.Reasoning)
	}
	fields, ok := target.Reasoning[request.Reasoning]
	if !ok || len(fields) == 0 {
		return nil, fmt.Errorf("model %s has no mapping for reasoning mode %q", target.ID, request.Reasoning)
	}
	return fields, nil
}

// validateCapabilities 检查请求必需的工具或图片能力是否由模型声明支持。
// 返回错误表示请求必需的工具或图片能力未被 spec 声明；它不校验消息 schema、输出上限或可选采样范围。
// spec.Inputs 使用精确匹配，tool_choice 即使未同时带 tools 也视为依赖工具能力。
func validateCapabilities(request *ChatRequest, spec config.ModelSpec) error {
	if (len(request.Tools) > 0 || hasToolChoice(request.ToolChoice)) && !spec.SupportsTools {
		// 即使未提供 tools，显式非 null 的 tool_choice 仍声明工具能力依赖，必须在出站前按同一契约拒绝。
		return fmt.Errorf("model does not support tools")
	}
	if !hasInput(spec.Inputs, "image") && containsImage(request.Messages) {
		// 只有模型 Inputs 未声明 image 时才扫描消息；声明含 image 时允许标准图片块透传。
		return fmt.Errorf("model does not support image input")
	}
	return nil
}

// hasToolChoice 判断原始 tool_choice 是否为非 null 的显式取值。
// 空白输入与 JSON null 按未提供处理；其余内容（字符串、对象等）均视为显式取值，本函数不校验值合法性。
func hasToolChoice(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	// 先裁掉 JSON 字节两侧空白，使前置/后置空白不会让 null 被误判为显式 tool_choice。
	return len(trimmed) > 0 && string(trimmed) != "null"
}

// hasInput 判断模型输入能力列表是否包含指定类型。
// 精确匹配字符串，不做大小写折叠或空白归一化。
func hasInput(inputs []string, wanted string) bool {
	for _, input := range inputs {
		// 输入能力名按精确字符串比较，配置中的值必须与查询值（如 "image"）一致，不做大小写折叠。
		if input == wanted {
			return true
		}
	}
	return false
}

// containsImage 检查标准消息内容中是否含有图片块。
// 只识别数组形式 content 中 type 为 image、image_url、input_image 的块；
// 不校验消息 schema，非对象消息/块与非数组 content 直接跳过，由调用链后续校验负责拒绝非法结构。
func containsImage(messages []json.RawMessage) bool {
	for _, raw := range messages {
		var message map[string]any
		if json.Unmarshal(raw, &message) != nil {
			// 无法解析为 JSON 对象的消息不属于可识别标准图片结构，跳过；这里不承担消息结构报错。
			continue
		}
		content, ok := message["content"].([]any)
		if !ok {
			// 字符串 content 只含文本，缺少 content 或非数组形状也不在本函数能力识别范围内。
			continue
		}
		for _, part := range content {
			item, ok := part.(map[string]any)
			if !ok {
				// content 数组中非对象的元素无法携带 type 字段，跳过等待后续请求校验处理。
				continue
			}
			// 三种兼容图片块类型按 type 精确匹配，覆盖标准块、OpenAI image_url 与 input_image 形式。
			switch item["type"] {
			case "image", "image_url", "input_image":
				return true
			}
		}
	}
	return false
}

// clamp 把采样值限制在模型声明范围内，避免可选值越界导致上游拒绝。
// 范围由受信任的模型参数提供，调用方须保证 minimum <= maximum。
func clamp(value, minimum, maximum float64) float64 {
	// 低于下限或高于上限时直接夹逼到声明边界，防止可选采样值越界导致上游拒绝整个请求。
	if value < minimum {
		return minimum
	}
	if value > maximum {
		return maximum
	}
	return value
}

// setPath 将点分普通路径写成常量，缺失的中间对象自动创建。
// path 约定为以点分隔的非空普通字段路径，不支持数组索引或转义；body 必须非 nil。
// 已有非对象中间值会被覆盖，路径冲突时后写覆盖先写，调用方需保证参数路径互不冲突。
func setPath(body map[string]any, path string, value any) {
	// 点分路径只按 '.' 切分，不支持转义或数组索引；路径来自模型参数配置而非客户端输入。
	parts := strings.Split(path, ".")
	current := body
	for _, part := range parts[:len(parts)-1] {
		next, ok := current[part].(map[string]any)
		if !ok {
			// 中间段缺失或类型不是 map 时重建为空对象并覆盖旧值；因此参数路径必须互不冲突且避开已写入的基础字段。
			next = map[string]any{}
			current[part] = next
		}
		current = next
	}
	// 最后一段直接写入常量，不检查已存在值或类型；同一路径重复出现时后写覆盖先写。
	current[parts[len(parts)-1]] = value
}
