// config_test.go 验证 internal/config 的配置加载契约：config.yaml 与极简 model.json 分离加载、
// 环境变量展开、扁平模型清单以及严格拒绝旧字段与协议 DSL 字段。
package config_test

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

func writeConfig(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func writeModels(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "model.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func validConfig() string {
	return `app:
  server:
    host: " 127.0.0.1 "
    port: 19090
  jwt:
    secret_key: "0123456789abcdef0123456789abcdef"
  log:
    level: debug
    path: ./logs/test.log
    max_size: 12
    max_backups: 3
    max_age: 7
    compress: true
  api_key:
    user_requests_per_minute: 12
  token:
    safety_ratio: 0.2
  usage:
    write_timeout_seconds: 3
database:
  mysql:
    username: modelgate
    password: db-password
    host: " 127.0.0.1 "
    port: 3306
    database: " modelgate "
    max_open_conns: 25
    max_idle_conns: 10
    conn_max_lifetime: 300
    conn_max_idle_time: 60
  redis:
    host: " localhost "
    port: 16379
    db: 2
    pool_size: 9
`
}

func validModelsJSON() string {
	return `{
  "default": "model-a",
  "providers": {
    "test": {
      "model-a": {
        "context": 8192,
        "output": 1024
      }
    }
  }
}`
}

// TestExampleConfigLoadsWithRequiredEnv 验证示例运行配置与仓库极简 model.json / provider.example.json 可正常加载。
func TestExampleConfigLoadsWithRequiredEnv(t *testing.T) {
	t.Setenv("MODELGATE_MYSQL_USER", "modelgate")
	t.Setenv("MODELGATE_MYSQL_PASSWORD", "example-db-password")
	t.Setenv("MODELGATE_JWT_SECRET", "test-jwt-secret-0123456789abcdef")
	t.Setenv("NVIDIA_API_KEY", "nv-test-key")
	t.Setenv("OPENCODE_API_KEY", "oc-test-key")

	cfg, err := config.Load(filepath.Join("..", "..", "config.example.yaml"))
	if err != nil {
		t.Fatalf("config.example.yaml is not usable with documented env vars: %v", err)
	}
	if cfg.Database.MySQL.Username != "modelgate" || cfg.Database.MySQL.Password != "example-db-password" {
		t.Fatal("example config did not expand env placeholders")
	}
	if cfg.App.JWT.SecretKey != "test-jwt-secret-0123456789abcdef" {
		t.Fatal("example config did not expand jwt secret")
	}
	if cfg.App.APIKey.UserRequestsPerMinute != 60 || cfg.App.Token.SafetyRatio != 0.05 || cfg.App.Usage.WriteTimeoutSeconds != 5 {
		t.Fatalf("unexpected example defaults: %+v %+v %+v", cfg.App.APIKey, cfg.App.Token, cfg.App.Usage)
	}

	registry, err := config.LoadModels(filepath.Join("..", "..", "model.json"))
	if err != nil {
		t.Fatalf("model.json is not usable: %v", err)
	}
	if registry.Default != "deepseek-v4.1-flash" || len(registry.Models) != 5 {
		t.Fatalf("model.json must default to deepseek-v4.1-flash with 5 models: default=%q count=%d", registry.Default, len(registry.Models))
	}
	if got := registry.ProviderNames(); !reflect.DeepEqual(got, []string{"nvidia", "opencode-go"}) {
		t.Fatalf("unexpected providers: %v", got)
	}

	providers, err := config.LoadProviders(filepath.Join("..", "..", "provider.example.json"), registry.ProviderNames())
	if err != nil {
		t.Fatalf("provider.example.json is not usable: %v", err)
	}
	if providers["nvidia"].BaseURL != "https://integrate.api.nvidia.com/v1" || providers["opencode-go"].BaseURL != "https://opencode.ai/inference/go/openai/v1" {
		t.Fatalf("unexpected provider base_urls: %+v", providers)
	}

	byID := make(map[string]config.ModelSpec, len(registry.Models))
	for _, model := range registry.Models {
		byID[model.ID] = model
	}
	for _, id := range []string{
		"deepseek-v4.1-flash",
		"deepseek-v4.1-flash-fast",
		"nvidia/nemotron-3.5-super-vl-120b-a12b",
		"minimaxai/minimax-m3.1-flash",
		"stepfun-ai/step-5-preview",
	} {
		if !byID[id].Vision {
			t.Fatalf("expected vision=true for %s, got %+v", id, byID[id])
		}
	}
}

func TestLoadNestedConfig(t *testing.T) {
	cfg, err := config.Load(writeConfig(t, validConfig()))
	if err != nil {
		t.Fatal(err)
	}
	want := config.Config{
		App: config.AppConfig{
			Server: config.ServerConfig{Host: "127.0.0.1", Port: 19090},
			JWT:    config.JWTConfig{SecretKey: "0123456789abcdef0123456789abcdef"},
			Log:    config.LoggerConfig{Level: "debug", Path: "./logs/test.log", MaxSize: 12, MaxBackups: 3, MaxAge: 7, Compress: true},
			APIKey: config.APIKeyConfig{UserRequestsPerMinute: 12},
			Token:  config.TokenConfig{SafetyRatio: 0.2},
			Usage:  config.UsageConfig{WriteTimeoutSeconds: 3},
		},
		Database: config.DatabaseConfig{
			MySQL: config.MySQLConfig{
				Username: "modelgate", Password: "db-password", Host: "127.0.0.1", Port: 3306,
				Database: "modelgate", MaxOpenConns: 25, MaxIdleConns: 10, ConnMaxLifetime: 300, ConnMaxIdleTime: 60,
			},
			Redis: config.RedisConfig{Host: "localhost", Port: 16379, DB: 2, PoolSize: 9},
		},
	}
	if !reflect.DeepEqual(cfg, &want) {
		t.Fatalf("nested configuration values or normalization changed: %+v", cfg)
	}
}

func TestLoadExpandsEnabledEnvReferences(t *testing.T) {
	t.Setenv("MODELGATE_TEST_DB_USER", "env-user")
	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "env-password")
	input := validConfig()
	input = strings.Replace(input, "username: modelgate", "username: ${MODELGATE_TEST_DB_USER}", 1)
	input = strings.Replace(input, "password: db-password", "password: ${MODELGATE_TEST_DB_PASSWORD}", 1)
	cfg, err := config.Load(writeConfig(t, input))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Database.MySQL.Username != "env-user" || cfg.Database.MySQL.Password != "env-password" {
		t.Fatal("environment references were not expanded")
	}
	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "")
	if _, err := config.Load(writeConfig(t, input)); err == nil || !strings.Contains(err.Error(), "MODELGATE_TEST_DB_PASSWORD") {
		t.Fatalf("empty referenced env var should fail startup: %v", err)
	}
}

func TestLoadValidation(t *testing.T) {
	base := validConfig()
	cases := []struct {
		name, old, new, wantErr string
	}{
		{"missing jwt secret", "  jwt:\n    secret_key: \"0123456789abcdef0123456789abcdef\"\n", "", "jwt secret_key is required"},
		{"unknown field", "    user_requests_per_minute: 12", "    user_requests_per_minute: 12\n    admin_key: x", "admin_key"},
		{"mysql host missing", "host: \" 127.0.0.1 \"\n    port: 3306", "host: \"  \"\n    port: 3306", "mysql host"},
		{"mysql username missing", "username: modelgate", `username: ""`, "mysql username"},
		{"mysql password missing", "password: db-password", `password: ""`, "mysql password"},
		{"mysql database missing", `database: " modelgate "`, `database: " "`, "mysql database"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			content := strings.Replace(base, tc.old, tc.new, 1)
			if content == base {
				t.Fatalf("test replacement did not change config for %q", tc.old)
			}
			_, err := config.Load(writeConfig(t, content))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

func TestLoadAcceptsUnconstrainedValues(t *testing.T) {
	content := validConfig()
	replacements := [][2]string{
		{`secret_key: "0123456789abcdef0123456789abcdef"`, `secret_key: "short"`},
		{"port: 19090", "port: 70000"},
		{"user_requests_per_minute: 12", "user_requests_per_minute: 0"},
		{"safety_ratio: 0.2", "safety_ratio: 1"},
		{"write_timeout_seconds: 3", "write_timeout_seconds: 0"},
		{"port: 3306", "port: 70000"},
		{"max_open_conns: 25", "max_open_conns: 0"},
		{"max_idle_conns: 10", "max_idle_conns: 30"},
		{"conn_max_lifetime: 300", "conn_max_lifetime: 0"},
		{"conn_max_idle_time: 60", "conn_max_idle_time: 0"},
		{"port: 16379", "port: 0"},
		{"db: 2", "db: -1"},
		{"pool_size: 9", "pool_size: -1"},
	}
	for _, replacement := range replacements {
		content = strings.Replace(content, replacement[0], replacement[1], 1)
	}
	if _, err := config.Load(writeConfig(t, content)); err != nil {
		t.Fatalf("unconstrained values must not fail startup: %v", err)
	}
}

// TestLoadModelsNormalizesFlatEntries 验证扁平厂商清单的去空白规范化与可选 vision。
func TestLoadModelsNormalizesFlatEntries(t *testing.T) {
	input := `{
  "default": " model-a ",
  "providers": {
    " test ": {
      " model-a ": { "context": 8192, "output": 1024 },
      "model-b": { "context": 16384, "output": 2048, "vision": true }
    }
  }
}`
	registry, err := config.LoadModels(writeModels(t, input))
	if err != nil {
		t.Fatal(err)
	}
	if registry.Default != "model-a" || len(registry.Models) != 2 {
		t.Fatalf("unexpected registry: %+v", registry)
	}
	a, b := registry.Models[0], registry.Models[1]
	if a.ID != "model-a" || a.Provider != "test" || a.Vision {
		t.Fatalf("unexpected model-a: %+v", a)
	}
	if b.ID != "model-b" || b.Provider != "test" || !b.Vision {
		t.Fatalf("unexpected model-b: %+v", b)
	}
}

// TestLoadModelsRejectsInvalidAndLegacyFields 验证 model.json 的全部启动不变量及已删除旧/DSL 字段拒绝。
func TestLoadModelsRejectsInvalidAndLegacyFields(t *testing.T) {
	base := validModelsJSON()
	cases := []struct {
		name, content, wantErr string
	}{
		{"invalid context", strings.Replace(base, `"context": 8192`, `"context": 0`, 1), "context or output"},
		{"output equals context", strings.Replace(base, `"output": 1024`, `"output": 8192`, 1), "context or output"},
		{"missing default", strings.Replace(base, `"default": "model-a"`, `"default": "missing"`, 1), "not registered"},
		{"blank default", strings.Replace(base, `"default": "model-a"`, `"default": ""`, 1), "not registered"},
		{"no models", `{"default": "model-a", "providers": {}}`, "at least one chat model"},
		{"empty provider models", `{"default": "model-a", "providers": {"test": {}}}`, "must declare at least one model"},
		{"nested models field", strings.Replace(base, `"model-a":`, `"models": {"model-a":`, 1) + "}", "decode json"},
		{"legacy base_url field", strings.Replace(base, `"output": 1024`, `"output": 1024, "base_url": "https://x.test"`, 1), "base_url"},
		{"legacy inputs field", strings.Replace(base, `"output": 1024`, `"output": 1024, "inputs": ["text"]`, 1), "inputs"},
		{"legacy supports_tools field", strings.Replace(base, `"output": 1024`, `"output": 1024, "supports_tools": true`, 1), "supports_tools"},
		{"legacy output_limit_field", strings.Replace(base, `"output": 1024`, `"output": 1024, "output_limit_field": "max_tokens"`, 1), "output_limit_field"},
		{"legacy reasoning field", strings.Replace(base, `"output": 1024`, `"output": 1024, "reasoning": {}`, 1), "reasoning"},
		{"legacy protocol field", strings.Replace(base, `"output": 1024`, `"output": 1024, "protocol": "openai-chat"`, 1), "protocol"},
		{"legacy upstream alias", strings.Replace(base, `"output": 1024`, `"output": 1024, "upstream": "upstream-a"`, 1), "upstream"},
		{"duplicate model across providers", `{
  "default": "model-a",
  "providers": {
    "p1": { "model-a": { "context": 8192, "output": 1024 } },
    "p2": { "model-a": { "context": 8192, "output": 1024 } }
  }
}`, "invalid or duplicated"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := config.LoadModels(writeModels(t, tc.content))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

func TestLoadRejectsEmbeddedModels(t *testing.T) {
	content := validConfig() + "models: []\n"
	if _, err := config.Load(writeConfig(t, content)); err == nil || !strings.Contains(err.Error(), "models") {
		t.Fatalf("embedded models key must be rejected, got %v", err)
	}
}
