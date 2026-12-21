// catalog.go 保存显式登记的回答模型与上游路由，是聊天请求解析模型的唯一入口。
// 模型的能力、限制和请求档案随路由一起解析，服务层不再从第二份配置查找。
// 目录只保存规范化路由与请求档案，不持有 Provider 连接凭据或代理处理器，也不读取配置文件。
package llm

import (
	"errors"
	"fmt"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
)

// ErrModelNotFound 表示公开模型名不在目录中；Resolve 会用该哨兵包装错误，调用方可用 errors.Is 判断。
var ErrModelNotFound = errors.New("model not found")

// ModelRoute 是目录中的一条回答模型记录；公开 ID、Provider、上游模型和能力统一来自 Spec。
// Profile 是编译请求使用的受信任参数档案，目录返回后调用方不得修改其嵌套映射。
type ModelRoute struct {
	Spec    config.ModelSpec
	Profile config.ModelProfile
}

// Target 是一次模型解析的结果，直接复用 ModelRoute，避免两份相同字段结构漂移。
type Target = ModelRoute

// Catalog 保存启动时构建的模型路由，构建后只读。
// 构建完成后不再修改内部映射，可被多个请求 goroutine 并发调用 Models 与 Resolve 而无需加锁。
type Catalog struct {
	models map[string]ModelRoute
}

// NewCatalog 规范化公开模型 ID、Provider 与上游模型并校验 Provider 引用，返回只读目录。
// 键与字段去除首尾空白后 ID 不得为空或重复，Provider 必须存在于 providers，UpstreamModel 不得为空；
// 任意一条非法即整体失败，不返回半初始化目录。它不校验 ModelProfile 结构或上下文/输出预算，也不保存 providers 中凭据，
// 嵌套 Inputs/Profile 引用由调用方保证构建后不再修改。
func NewCatalog(models map[string]ModelRoute, providers map[string]config.Provider) (*Catalog, error) {
	normalized := make(map[string]ModelRoute, len(models))
	for rawName, route := range models {
		// 对公开键去首尾空白，使配置别名与 Resolve 的清理规则一致，避免带空白 ID 无法通过请求解析。
		name := strings.TrimSpace(rawName)
		if name == "" {
			return nil, fmt.Errorf("model id is required")
		}
		// 规范化后再查重，防止 "alias" 与 " alias " 这类键在映射中静默互相覆盖。
		if _, duplicated := normalized[name]; duplicated {
			return nil, fmt.Errorf("model %s is duplicated", name)
		}
		// 公开 ID 统一回写到 Spec，确保目录键、能力查询和 Resolve 返回的 ID 始终一致。
		route.Spec.ID = name
		// Provider 与 UpstreamModel 同样去首尾空白，后续用规范化值做引用校验和出站路由。
		route.Spec.Provider = strings.TrimSpace(route.Spec.Provider)
		route.Spec.UpstreamModel = strings.TrimSpace(route.Spec.UpstreamModel)
		// 只检查 Provider 名称已加载；凭据保留在代理层，目录不保存，避免配置对象在路由层扩散。
		if _, ok := providers[route.Spec.Provider]; !ok {
			return nil, fmt.Errorf("model %s references unknown provider %q", name, route.Spec.Provider)
		}
		// 上游模型名是出站请求的必填 model 字段，空值必须在启动阶段拒绝而不是等请求发往供应商才失败。
		if route.Spec.UpstreamModel == "" {
			return nil, fmt.Errorf("model %s: upstream model is required", name)
		}
		normalized[name] = route
	}
	// 返回只读目录包装内部新映射，不持有或修改调用方传入的原始 map 结构。
	return &Catalog{models: normalized}, nil
}

// Models 返回公开模型名到路由副本的映射；Inputs 已复制，
// 其余配置字段由调用方视为只读，不得修改嵌套档案。
// 该函数可并发调用，每次返回新的顶层 map；Profile 等未深拷贝的嵌套引用仍共享，不能修改。
func (c *Catalog) Models() map[string]ModelRoute {
	out := make(map[string]ModelRoute, len(c.models))
	for name, route := range c.models {
		// Inputs 是调用方可能按切片修改的能力列表，复制一份并隔离底层数组，避免污染目录中的检查条件。
		route.Spec.Inputs = append([]string(nil), route.Spec.Inputs...)
		out[name] = route
	}
	return out
}

// Resolve 根据公开模型名查找路由；未知模型明确返回错误，不回退到其他模型。
// 会去除请求模型名首尾空白，与 NewCatalog 的键规范化一致；未知或空模型返回包装 ErrModelNotFound 的错误，
// 默认模型回退由服务层负责。返回的 Target 中的嵌套配置与目录共享，只读使用。
func (c *Catalog) Resolve(model string) (Target, error) {
	model = strings.TrimSpace(model)
	// 目录键和查询都做去空白，避免配置中的别名因首尾空白无法解析；空串同样按未找到处理。
	route, ok := c.models[model]
	if !ok {
		// 保留哨兵错误供 errors.Is 判断，同时附带模型名便于日志定位；不回退到默认模型，避免误路由到其他供应商。
		return Target{}, fmt.Errorf("%w: %s", ErrModelNotFound, model)
	}
	// 返回路由副本；Spec.Inputs 与 Profile 嵌套映射仍共享目录引用，调用方不得修改。
	return Target{Spec: route.Spec, Profile: route.Profile}, nil
}
