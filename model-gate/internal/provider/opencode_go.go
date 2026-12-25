// opencode_go.go 实现 OpenCode Go 厂商的请求编译与协议差异。
// 该厂商使用 DeepSeek 风格的 thinking 开关与 reasoning_effort，并依赖会话请求头做上游会话关联；
// 如需调整协议细节，仅修改本文件，不影响其他厂商。
package provider

import "github.com/coustea/ModelGate/internal/config"

// OpenCodeGo 是 opencode-go 厂商在 model.json 与 provider.json 中的标准标识。
const OpenCodeGo = "opencode-go"

// openCodeSessionHeader 是代理层向 OpenCode Go 注入的会话头名称，值取 X-Run-ID 或随机会话 ID。
const openCodeSessionHeader = "x-opencode-session"

// openCodeGoVendor 绑定 OpenCode Go 的会话头与请求编译实现。
var openCodeGoVendor = vendor{
	sessionHeader: openCodeSessionHeader,
	compile:       compileOpenCodeGo,
}

// compileOpenCodeGo 按 OpenCode Go（DeepSeek）协议写入 thinking 开关与 reasoning_effort。
func compileOpenCodeGo(spec config.ModelSpec, req *ChatRequest) ([]byte, error) {
	body, err := BaseCompile(spec, req)
	if err != nil {
		return nil, err
	}
	switch req.Reasoning {
	case "off":
		// 关闭思考时只写 disabled，不携带 reasoning_effort，避免上游仍按默认档位推理。
		body["thinking"] = map[string]any{"type": "disabled"}
	case "low", "high", "max":
		body["thinking"] = map[string]any{"type": "enabled"}
		body["reasoning_effort"] = req.Reasoning
	}
	return EncodeBody(body)
}
