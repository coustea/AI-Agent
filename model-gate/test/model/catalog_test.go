// catalog_test.go 验证模型目录的供应商关联、上游模型解析与错误边界。
package model_test

import (
	"errors"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/model"
)

// TestCatalogResolve 验证别名只用于对调用方，上游使用配置中的真实模型名。
func TestCatalogResolve(t *testing.T) {
	catalog, err := model.NewCatalog(map[string]config.ModelSpec{
		"alias": {Provider: "nvidia", UpstreamModel: "vendor/upstream", RequestProfile: "openai", ContextWindow: 8192, MaxOutputTokens: 1024, Tokenizer: "heuristic"},
	}, map[string]config.Provider{"nvidia": {BaseURL: "https://upstream.test/v1", APIKey: "secret"}})
	if err != nil {
		t.Fatal(err)
	}
	target, err := catalog.Resolve(" alias ")
	if err != nil {
		t.Fatal(err)
	}
	if target.Name != "alias" || target.UpstreamModel != "vendor/upstream" || target.ProviderName != "nvidia" || target.Provider.APIKey != "secret" {
		t.Fatalf("unexpected target: %+v", target)
	}
	if _, err := catalog.Resolve("missing"); !errors.Is(err, model.ErrModelNotFound) {
		t.Fatalf("missing model error = %v", err)
	}
}

// TestCatalogRejectsUnknownProviderAndProfile 验证启动配置错误不会被静默接受。
func TestCatalogRejectsUnknownProviderAndProfile(t *testing.T) {
	spec := config.ModelSpec{Provider: "missing", ContextWindow: 8192, MaxOutputTokens: 1024, Tokenizer: "heuristic"}
	if _, err := model.NewCatalog(map[string]config.ModelSpec{"alias": spec}, nil); err == nil {
		t.Fatal("unknown provider accepted")
	}
	spec.Provider = "nvidia"
	spec.RequestProfile = "unknown-profile"
	if _, err := model.NewCatalog(map[string]config.ModelSpec{"alias": spec}, map[string]config.Provider{"nvidia": {}}); err == nil {
		t.Fatal("unknown request profile accepted")
	}
}
