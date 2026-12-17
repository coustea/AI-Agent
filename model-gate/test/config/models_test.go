package config_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

func writeModelsFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "models.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadModelsAndValidateProviders(t *testing.T) {
	path := writeModelsFile(t, `{
  "demo/model": {
    "provider": "nvidia",
    "context_window": 131072,
    "max_output_tokens": 8192,
    "tokenizer": "heuristic",
    "supports_vision": true,
    "supports_tools": true
  }
}`)
	models, err := config.LoadModels(path)
	if err != nil {
		t.Fatal(err)
	}
	spec, ok := models["demo/model"]
	if !ok || spec.ContextWindow != 131072 || spec.MaxOutputTokens != 8192 || !spec.SupportsVision || !spec.SupportsTools ||
		spec.UpstreamModel != "demo/model" || spec.RequestProfile != "openai" {
		t.Fatalf("unexpected models: %+v", models)
	}
}

func TestLoadModelsValidation(t *testing.T) {
	valid := func(fields string) string {
		return `{"demo/model":{` + fields + `}}`
	}
	cases := []struct {
		name, content, wantErr string
	}{
		{"empty object", `{}`, "no models configured"},
		{"blank model id", `{" ":{"provider":"p","context_window":10,"max_output_tokens":5,"tokenizer":"heuristic"}}`, "invalid model id"},
		{"missing provider", valid(`"context_window":10,"max_output_tokens":5,"tokenizer":"heuristic"`), "provider is required"},
		{"zero context", valid(`"provider":"p","context_window":0,"max_output_tokens":5,"tokenizer":"heuristic"`), "context_window"},
		{"zero output", valid(`"provider":"p","context_window":10,"max_output_tokens":0,"tokenizer":"heuristic"`), "max_output_tokens"},
		{"output not below context", valid(`"provider":"p","context_window":10,"max_output_tokens":10,"tokenizer":"heuristic"`), "less than context_window"},
		{"missing tokenizer", valid(`"provider":"p","context_window":10,"max_output_tokens":5`), "tokenizer is required"},
		{"thinking without efforts", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":true}`), "supported_efforts is required"},
		{"thinking default not supported", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":true,"default_effort":"high","supported_efforts":["low"]}`), "not in supported_efforts"},
		{"thinking cannot disable", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":true,"default_effort":"low","supported_efforts":["none","low"],"allow_disable":false}`), "allow_disable=false"},
		{"thinking duplicate effort", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":true,"default_effort":"low","supported_efforts":["low","low"]}`), "duplicate reasoning_effort"},
		{"disabled thinking settings", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":false,"default_effort":"low"}`), "thinking is disabled"},
		{"budget outside qwen profile", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":true,"default_effort":"high","supported_efforts":["high"],"budget":true}`), "thinking.budget"},
		{"disabled thinking allow_disable", valid(`"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","thinking":{"supported":false,"allow_disable":true}`), "thinking is disabled"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := config.LoadModels(writeModelsFile(t, tc.content))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("got %v, want error containing %q", err, tc.wantErr)
			}
		})
	}
	if _, err := config.LoadModels(filepath.Join(t.TempDir(), "missing.json")); err == nil {
		t.Fatal("missing models file was not rejected")
	}
	if _, err := config.LoadModels(writeModelsFile(t, `{bad`)); err == nil {
		t.Fatal("malformed models file was not rejected")
	}
}

// TestLoadRepoModels 验证仓库实际模型配置符合新的能力与思考声明格式。
func TestLoadRepoModels(t *testing.T) {
	models, err := config.LoadModels("../../models.json")
	if err != nil {
		t.Fatal(err)
	}
	if len(models) < 4 {
		t.Fatalf("expected repository models, got %d", len(models))
	}
	for name, spec := range models {
		if spec.UpstreamModel == "" || spec.RequestProfile == "" {
			t.Fatalf("model %s is missing upstream_model/request_profile", name)
		}
	}
}

// TestStrictJSONConfig 验证模型和供应商配置拒绝未知字段与尾部多余 JSON。
func TestStrictJSONConfig(t *testing.T) {
	modelConfig := `{"demo/model":{"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic","unknown_field":1}}`
	if _, err := config.LoadModels(writeModelsFile(t, modelConfig)); err == nil || !strings.Contains(err.Error(), "unknown field") {
		t.Fatalf("unknown model field was not rejected: %v", err)
	}
	trailingModels := `{"demo/model":{"provider":"p","context_window":100,"max_output_tokens":5,"tokenizer":"heuristic"}} {}`
	if _, err := config.LoadModels(writeModelsFile(t, trailingModels)); err == nil || !strings.Contains(err.Error(), "trailing") {
		t.Fatalf("trailing model JSON was not rejected: %v", err)
	}
	providerPath := writeModelsFile(t, `{"p":{"base_url":"http://upstream.test/v1","api_key":"x","unknown_field":1}}`)
	if _, err := config.LoadProviders(providerPath); err == nil || !strings.Contains(err.Error(), "unknown field") {
		t.Fatalf("unknown provider field was not rejected: %v", err)
	}
	providerPath = writeModelsFile(t, `{"p":{"base_url":"http://upstream.test/v1"}} {}`)
	if _, err := config.LoadProviders(providerPath); err == nil || !strings.Contains(err.Error(), "trailing") {
		t.Fatalf("trailing provider JSON was not rejected: %v", err)
	}
}

// TestLoadProvidersRequiresEnvSecrets 验证真实密钥通过环境变量注入，模板占位符
// 不会被当成字符串发送给供应商，缺失必需环境变量会在启动阶段失败。
func TestLoadProvidersRequiresEnvSecrets(t *testing.T) {
	t.Setenv("TEST_SPARK_KEY", "spark-env-value")
	t.Setenv("TEST_NVIDIA_KEY", "nvidia-env-value")
	t.Setenv("TEST_MODELSCOPE_KEY", "modelscope-env-value")
	path := writeModelsFile(t, `{
  "spark": {"base_url":"https://spark.test/v2","api_key":"${TEST_SPARK_KEY}"},
  "nvidia": {"base_url":"https://nvidia.test/v1","api_key":"${TEST_NVIDIA_KEY}"},
  "modelscope": {"base_url":"https://modelscope.test/v1","api_key":"${TEST_MODELSCOPE_KEY}"},
  "llamacpp": {"base_url":"http://127.0.0.1:8080/v1","api_key":""}
}`)
	providers, err := config.LoadProviders(path)
	if err != nil {
		t.Fatal(err)
	}
	if providers["nvidia"].APIKey != "nvidia-env-value" || providers["llamacpp"].APIKey != "" {
		t.Fatalf("unexpected provider values loaded")
	}

	missingPath := writeModelsFile(t, `{"nvidia":{"base_url":"https://nvidia.test/v1","api_key":"${TEST_MISSING_PROVIDER_KEY}"}}`)
	t.Setenv("TEST_MISSING_PROVIDER_KEY", "")
	if _, err := config.LoadProviders(missingPath); err == nil || !strings.Contains(err.Error(), "TEST_MISSING_PROVIDER_KEY") {
		t.Fatalf("missing provider env var was accepted: %v", err)
	}

	emptyPath := writeModelsFile(t, `{"nvidia":{"base_url":"https://nvidia.test/v1","api_key":""}}`)
	if _, err := config.LoadProviders(emptyPath); err == nil || !strings.Contains(err.Error(), "api_key is required") {
		t.Fatalf("missing required provider key was accepted: %v", err)
	}
}

func TestProviderExampleLoadsWithEnv(t *testing.T) {
	t.Setenv("SPARK_API_KEY", "spark-key")
	t.Setenv("NVIDIA_API_KEY", "nvidia-key")
	t.Setenv("MODELSCOPE_API_KEY", "modelscope-key")
	providers, err := config.LoadProviders("../../provider.example.json")
	if err != nil {
		t.Fatalf("provider.example.json is not usable with documented env vars: %v", err)
	}
	if len(providers) != 4 || providers["llamacpp"].APIKey != "" {
		t.Fatalf("unexpected provider example: %+v", providers)
	}
}
