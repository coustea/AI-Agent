// nvidia.go 实现 NVIDIA NIM 厂商的请求编译与逐模型协议差异。
// 不同 NIM 模型对 reasoning_effort 与 tool_choice 的支持不一致：差异只在本文件维护，
// 统一骨架、校验与序列化仍由 chat.go 提供，不影响其他厂商。
package provider

import (
	"fmt"

	"github.com/coustea/ModelGate/internal/config"
)

// NVIDIA 是 nvidia 厂商在 model.json 与 provider.json 中的标准标识。
const NVIDIA = "nvidia"

// nvidiaProfile 描述单个 NIM 模型接受的请求字段差异。
// reasoning 把规范思考档位映射为上游 reasoning_effort；nil 表示模型不接受该字段，编译时省略。
// toolChoice 表示模型是否接受显式 tool_choice；不支持时在出站前拒绝，避免上游返回校验错误。
type nvidiaProfile struct {
	reasoning  map[string]string
	toolChoice bool
}

// nvidiaProfiles 按公开模型 ID（即上游模型名）登记已知的 NIM 请求协议差异。
// 未登记模型没有经过验证的思考/工具字段契约，在启动校验与编译阶段直接拒绝，不再隐式回落默认字段。
var nvidiaProfiles = map[string]nvidiaProfile{
	// Super VL 的 NIM 接口支持 none/low/high 三档 effort，规范 high/max 合并为 high。
	"nvidia/nemotron-3.5-super-vl-120b-a12b": {
		reasoning:  map[string]string{"off": "none", "low": "low", "high": "high", "max": "high"},
		toolChoice: true,
	},
	// MiniMax M3.1 Flash 的 NIM 请求 schema 不支持 reasoning_effort 与 tool_choice，
	// 推理由模型自身决定；tools 仍受支持，因此保留统一工具调用能力。
	"minimaxai/minimax-m3.1-flash": {
		reasoning:  nil,
		toolChoice: false,
	},
	// Step 5 Preview 推理始终开启且宿主 API 没有推理控制字段，支持 tools 与 tool_choice。
	"stepfun-ai/step-5-preview": {
		reasoning:  nil,
		toolChoice: true,
	},
}

// nvidiaVendor 绑定 NVIDIA 的请求编译与启动规格校验；该上游不需要额外的会话请求头。
var nvidiaVendor = vendor{compile: compileNVIDIA, validate: validateNVIDIA}

// validateNVIDIA 校验模型具备显式登记的 NIM 请求档案；缺失时返回配置错误并在启动阶段失败。
func validateNVIDIA(spec config.ModelSpec) error {
	if _, ok := nvidiaProfiles[spec.ID]; !ok {
		// 未登记模型无法确定 reasoning_effort 与 tool_choice 契约，不能靠猜测默认行为继续运行。
		return fmt.Errorf("no NVIDIA request profile registered")
	}
	return nil
}

// compileNVIDIA 在统一请求骨架上按模型档案追加 NIM 支持的思考与工具参数。
// 仅写入当前模型允许的字段：reasoning_effort 按 profile 映射，显式 tool_choice 在不支持时返回错误。
func compileNVIDIA(spec config.ModelSpec, req *ChatRequest) ([]byte, error) {
	body, err := BaseCompile(spec, req)
	if err != nil {
		return nil, err
	}
	profile, ok := nvidiaProfiles[spec.ID]
	if !ok {
		// 直接调用 Compile 绕过 Build 校验时同样拒绝未登记模型，避免退回未知协议默认值。
		return nil, fmt.Errorf("no NVIDIA request profile registered for model %s", spec.ID)
	}
	// 只有 profile 明确声明映射的模型才写入 reasoning_effort，避免 NIM 拒绝不支持的字段。
	if effort, exists := profile.reasoning[req.Reasoning]; exists {
		body["reasoning_effort"] = effort
	}
	// 部分 NIM 模型接受 tools 但不接受 tool_choice；显式约束无法生效时直接拒绝，不能静默丢弃。
	if _, hasChoice := body["tool_choice"]; hasChoice && !profile.toolChoice {
		return nil, fmt.Errorf("model does not support tool_choice")
	}
	return EncodeBody(body)
}
