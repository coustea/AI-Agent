// catalog_test.go 验证模型目录的供应商关联、上游模型解析与错误边界。
package model_test

import (
	"errors"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/llm"
)

// TestCatalogResolve 验证公开模型名解析到对应供应商、上游模型并携带模型档案。
func TestCatalogResolve(t *testing.T) {
	// 构造公开别名 alias，指向 nvidia 供应商的真实上游模型 vendor/upstream。
	spec := config.ModelSpec{ID: "alias", Provider: "nvidia", UpstreamModel: "vendor/upstream", Profile: "chat"}
	// 档案声明输出上限字段，验证解析结果会原样携带档案供后续编译使用。
	profile := config.ModelProfile{OutputLimitField: "max_tokens"}
	// 注册单条路由及对应供应商配置，目录构建应能建立完整引用关系。
	catalog, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"alias": {Spec: spec, Profile: profile},
	}, map[string]config.Provider{"nvidia": {BaseURL: "https://upstream.test/v1", APIKey: "secret"}})
	if err != nil {
		t.Fatal(err)
	}
	// 解析输入故意带首尾空白，验证公开模型名查询会先规范化再查找。
	target, err := catalog.Resolve(" alias ")
	if err != nil {
		t.Fatal(err)
	}
	// 返回目标需包含规范化 ID、正确供应商、上游模型与完整档案字段。
	if target.Spec.ID != "alias" || target.Spec.UpstreamModel != "vendor/upstream" || target.Spec.Provider != "nvidia" ||
		target.Spec.Profile != spec.Profile || target.Profile.OutputLimitField != profile.OutputLimitField {
		t.Fatalf("unexpected target: %+v", target)
	}
	// 未登记模型必须返回 ErrModelNotFound，供上层稳定映射为 404 而不回退其他模型。
	if _, err := catalog.Resolve("missing"); !errors.Is(err, llm.ErrModelNotFound) {
		t.Fatalf("missing model error = %v", err)
	}
}

// TestCatalogNormalizesWhitespace 验证模型 ID、Provider 与上游模型的首尾空白在构建目录时清理，
// 避免配置中带空白时目录键与解析输入不一致。
func TestCatalogNormalizesWhitespace(t *testing.T) {
	// 路由键、Provider 与上游模型都故意附带空白，验证构建阶段统一清理并保留合法引用。
	catalog, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"  alias  ": {Spec: config.ModelSpec{Provider: " nvidia ", UpstreamModel: " vendor/upstream "}},
	}, map[string]config.Provider{"nvidia": {}})
	if err != nil {
		t.Fatal(err)
	}
	// 用带空白的公开名解析，验证查询键与规范化后的目录键一致。
	target, err := catalog.Resolve(" alias ")
	if err != nil {
		t.Fatal(err)
	}
	// 路由内的 ID、Provider 与上游模型三项字符串都必须去掉首尾空白。
	if target.Spec.ID != "alias" || target.Spec.Provider != "nvidia" || target.Spec.UpstreamModel != "vendor/upstream" {
		t.Fatalf("route fields were not normalized: %+v", target.Spec)
	}
	// 对外暴露的模型映射键同样应为规范化后的 alias，且不残留原始空白键。
	models := catalog.Models()
	if _, ok := models["alias"]; !ok || len(models) != 1 {
		t.Fatalf("unexpected normalized model map: %+v", models)
	}
}

// TestCatalogRejectsInvalidRoutes 验证重复键、未知供应商与空上游模型不会被静默接受。
func TestCatalogRejectsInvalidRoutes(t *testing.T) {
	// 引用 providers 中未声明的供应商，构建必须失败以免运行时找不到对应代理。
	if _, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"alias": {Spec: config.ModelSpec{Provider: "missing", UpstreamModel: "upstream"}},
	}, nil); err == nil {
		t.Fatal("unknown provider accepted")
	}
	// 上游模型仅含空白，清理后为空，无法指向真实模型，必须被拒绝。
	if _, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"alias": {Spec: config.ModelSpec{Provider: "nvidia", UpstreamModel: " "}},
	}, map[string]config.Provider{"nvidia": {}}); err == nil {
		t.Fatal("empty upstream model accepted")
	}
	// 两个原始键清理后都等于 alias，构成重复模型 ID，不能按 map 遍历顺序随机覆盖。
	if _, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"alias":  {Spec: config.ModelSpec{Provider: "nvidia", UpstreamModel: "a"}},
		" alias": {Spec: config.ModelSpec{Provider: "nvidia", UpstreamModel: "b"}},
	}, map[string]config.Provider{"nvidia": {}}); err == nil {
		t.Fatal("normalized duplicated model id accepted")
	}
	// 模型 ID 仅含空白，清理后为空字符串，无法作为可解析的公开模型名。
	if _, err := llm.NewCatalog(map[string]llm.ModelRoute{
		"  ": {Spec: config.ModelSpec{Provider: "nvidia", UpstreamModel: "a"}},
	}, map[string]config.Provider{"nvidia": {}}); err == nil {
		t.Fatal("blank model id accepted")
	}
}
