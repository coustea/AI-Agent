// catalog_test.go 验证厂商装配：按 model.json 活跃厂商各建一个反向代理，并拒绝未注册厂商与缺失的厂商配置。
package model_test

import (
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/provider"
	"go.uber.org/zap"
)

// validSpec 构造测试模型规格；Provider 字段决定由哪个厂商编译与代理转发。
func validSpec(id, providerName string, vision bool) config.ModelSpec {
	return config.ModelSpec{
		ID:              id,
		Provider:        providerName,
		Vision:          vision,
		ContextWindow:   8192,
		MaxOutputTokens: 1024,
	}
}

// TestBuildCreatesSharedProxyPerProvider 验证两个活跃厂商各得到一个代理，且模型规格不重复建代理。
func TestBuildCreatesSharedProxyPerProvider(t *testing.T) {
	registry := &config.ModelRegistry{
		Default: "nvidia/nemotron-3.5-super-vl-120b-a12b",
		Models: []config.ModelSpec{
			validSpec("nvidia/nemotron-3.5-super-vl-120b-a12b", provider.NVIDIA, true),
			validSpec("minimaxai/minimax-m3.1-flash", provider.NVIDIA, false),
			validSpec("o1", provider.OpenCodeGo, true),
		},
	}
	handlers, closeFn, err := provider.Build(registry, map[string]config.ProviderConfig{
		provider.NVIDIA:     {BaseURL: "https://a.test/v1", APIKey: "k1"},
		provider.OpenCodeGo: {BaseURL: "https://b.test/v1", APIKey: "k2"},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeFn)
	if len(handlers) != 2 || handlers[provider.NVIDIA] == nil || handlers[provider.OpenCodeGo] == nil {
		t.Fatalf("unexpected handlers: %#v", handlers)
	}
}

// TestBuildRejectsUnregisteredProvider 验证 model.json 出现未注册厂商时启动失败。
func TestBuildRejectsUnregisteredProvider(t *testing.T) {
	registry := &config.ModelRegistry{
		Default: "m1",
		Models:  []config.ModelSpec{validSpec("m1", "unknown-vendor", false)},
	}
	_, _, err := provider.Build(registry, map[string]config.ProviderConfig{
		"unknown-vendor": {BaseURL: "https://a.test/v1", APIKey: "k1"},
	}, zap.NewNop())
	if err == nil || !strings.Contains(err.Error(), "no provider implementation registered") {
		t.Fatalf("expected unregistered provider error, got %v", err)
	}
}

// TestBuildRejectsMissingProviderConfig 验证活跃厂商在 provider.json 缺条目时启动失败。
func TestBuildRejectsMissingProviderConfig(t *testing.T) {
	registry := &config.ModelRegistry{
		Default: "nvidia/nemotron-3.5-super-vl-120b-a12b",
		Models:  []config.ModelSpec{validSpec("nvidia/nemotron-3.5-super-vl-120b-a12b", provider.NVIDIA, false)},
	}
	_, _, err := provider.Build(registry, map[string]config.ProviderConfig{}, zap.NewNop())
	if err == nil || !strings.Contains(err.Error(), "missing in provider.json") {
		t.Fatalf("expected missing provider error, got %v", err)
	}
}

// TestBuildRejectsUnregisteredNVIDIAModel 验证 NVIDIA 模型缺少显式请求档案时启动失败，而非运行期回落。
func TestBuildRejectsUnregisteredNVIDIAModel(t *testing.T) {
	registry := &config.ModelRegistry{
		Default: "unknown-nvidia-model",
		Models:  []config.ModelSpec{validSpec("unknown-nvidia-model", provider.NVIDIA, false)},
	}
	_, _, err := provider.Build(registry, map[string]config.ProviderConfig{
		provider.NVIDIA: {BaseURL: "https://a.test/v1", APIKey: "k1"},
	}, zap.NewNop())
	if err == nil || !strings.Contains(err.Error(), "no NVIDIA request profile") {
		t.Fatalf("expected missing NVIDIA profile error, got %v", err)
	}
}

// TestCompileRejectsUnknownProvider 验证非内置厂商无法通过编译分派。
func TestCompileRejectsUnknownProvider(t *testing.T) {
	_, err := provider.Compile(validSpec("m1", "unknown-vendor", false), &provider.ChatRequest{Reasoning: "off"})
	if err == nil || !strings.Contains(err.Error(), "unsupported provider") {
		t.Fatalf("expected unsupported provider error, got %v", err)
	}
}
