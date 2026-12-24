// config_test.go 验证 internal/config 的配置加载契约：配置文件与模型目录分离加载、
// YAML 嵌套字段解码与去空白、${NAME} 环境变量展开、必需字段校验、未约束运行参数透传，
// 以及 model.json 中逐模型参数与思考映射校验。
package config_test

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

// writeConfig 将给定 YAML 内容写入测试独占的临时目录并返回文件路径；
// 使用 0600 权限保存测试占位凭据，目录随 t.TempDir 自动清理。
func writeConfig(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// writeModels 将给定 JSON 内容写入测试独占临时目录的 model.json，供 LoadModels 校验。
func writeModels(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "model.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// validConfig 返回一份只含 app 与 database 分组的合法 YAML 基线；
// 故意为 host、database 等字段保留首尾空白，供加载与规范化用例复用。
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

// validModelsJSON 返回 model.json 的合法基线：一个模型直接携带自身参数与四档思考映射。
func validModelsJSON() string {
	return `{
  "models": [
    {
      "id": "model-a",
      "provider": "test",
      "upstream_model": "upstream-a",
      "inputs": ["text"],
      "supports_tools": true,
      "context_window": 8192,
      "max_output_tokens": 1024,
      "output_limit_field": "max_tokens",
      "temperature": { "min": 0, "max": 2 },
      "top_p": { "min": 0, "max": 1 },
      "stream_usage": false,
      "reasoning": {
        "off": { "thinking": { "type": "disabled" } },
        "low": { "thinking": { "type": "enabled" }, "reasoning_effort": "low" },
        "high": { "thinking": { "type": "enabled" }, "reasoning_effort": "high" },
        "max": { "thinking": { "type": "enabled" }, "reasoning_effort": "max" }
      }
    }
  ]
}`
}

// TestExampleConfigLoadsWithRequiredEnv 验证仓库示例运行配置与 model.json 可分别加载，
// 覆盖占位符展开、运行默认值，以及 NVIDIA/opencode-go 模型目录与思考映射。
func TestExampleConfigLoadsWithRequiredEnv(t *testing.T) {
	// 示例配置通过环境变量引用数据库凭据与 JWT 密钥；Setenv 会在用例结束后恢复原值。
	t.Setenv("MODELGATE_MYSQL_USER", "modelgate")
	t.Setenv("MODELGATE_MYSQL_PASSWORD", "example-db-password")
	t.Setenv("MODELGATE_JWT_SECRET", "test-jwt-secret-0123456789abcdef")
	// 从 test/config 包工作目录回到仓库根目录读取实际跟踪的示例文件，防止文档示例与 Load 契约漂移。
	cfg, err := config.Load(filepath.Join("..", "..", "config.example.yaml"))
	if err != nil {
		t.Fatalf("config.example.yaml is not usable with documented env vars: %v", err)
	}
	// 数据库用户名/密码与 JWT 密钥都必须展开为环境变量值，而不是保留占位符文本。
	if cfg.Mysql.Username != "modelgate" || cfg.Mysql.Password != "example-db-password" {
		t.Fatal("example config did not expand env placeholders")
	}
	if cfg.JWT.SecretKey != "test-jwt-secret-0123456789abcdef" {
		t.Fatal("example config did not expand jwt secret")
	}
	// 断言示例运行参数与 Load 默认值一致：限流 60、安全比例 0.05、Usage 写库超时 5 秒。
	if cfg.APIKey.UserRequestsPerMinute != 60 || cfg.Token.SafetyRatio != 0.05 || cfg.Usage.WriteTimeoutSeconds != 5 {
		t.Fatalf("unexpected example defaults: %+v %+v %+v", cfg.APIKey, cfg.Token, cfg.Usage)
	}
	// 回答模型从独立 model.json 读取；优先模型必须是 opencode-go/deepseek-v4.1-flash，只保留 NVIDIA 与 opencode-go。
	registry, err := config.LoadModels(filepath.Join("..", "..", "model.json"))
	if err != nil {
		t.Fatalf("model.json is not usable: %v", err)
	}
	wantProviders := map[string]string{
		"deepseek-v4.1-flash":                    "opencode-go",
		"deepseek-v4.1-flash-fast":               "opencode-go",
		"nvidia/nemotron-3.5-super-vl-120b-a12b": "nvidia",
		"minimaxai/minimax-m3.1-flash":           "nvidia",
	}
	if len(registry.Models) != len(wantProviders) || registry.Models[0].ID != "deepseek-v4.1-flash" {
		t.Fatalf("model.json must prioritize deepseek with only NVIDIA/opencode-go: %+v", registry.Models)
	}
	byID := make(map[string]config.ModelSpec, len(registry.Models))
	for _, model := range registry.Models {
		if wantProviders[model.ID] != model.Provider {
			t.Fatalf("unexpected example model provider for %s: got %q", model.ID, model.Provider)
		}
		byID[model.ID] = model
	}
	// DeepSeek 关闭档显式 disabled，启用档同时写入 thinking.type=enabled 与 effort。
	reasoning := byID["deepseek-v4.1-flash"].Reasoning
	offThinking, _ := reasoning["off"]["thinking"].(map[string]any)
	lowThinking, _ := reasoning["low"]["thinking"].(map[string]any)
	highThinking, _ := reasoning["high"]["thinking"].(map[string]any)
	maxThinking, _ := reasoning["max"]["thinking"].(map[string]any)
	if offThinking["type"] != "disabled" || lowThinking["type"] != "enabled" || highThinking["type"] != "enabled" || maxThinking["type"] != "enabled" {
		t.Fatalf("deepseek on/off mapping incomplete: %#v", reasoning)
	}
	if reasoning["low"]["reasoning_effort"] != "low" || reasoning["high"]["reasoning_effort"] != "high" || reasoning["max"]["reasoning_effort"] != "max" {
		t.Fatalf("deepseek effort mapping incomplete: %#v", reasoning)
	}
	if _, exists := reasoning["medium"]; exists {
		t.Fatalf("legacy medium reasoning mode must not remain: %#v", reasoning)
	}
	// NVIDIA 模型各自携带 reasoning_effort 映射；off 显式 none，max 收敛到上游支持的 high。
	for _, id := range []string{"nvidia/nemotron-3.5-super-vl-120b-a12b", "minimaxai/minimax-m3.1-flash"} {
		effort := byID[id].Reasoning
		if effort["off"]["reasoning_effort"] != "none" || effort["low"]["reasoning_effort"] != "low" ||
			effort["high"]["reasoning_effort"] != "high" || effort["max"]["reasoning_effort"] != "high" {
			t.Fatalf("NVIDIA model %s reasoning mapping incomplete: %#v", id, effort)
		}
	}
}

// TestLoadNestedConfig 验证运行配置按 app/database 完整解码与首尾空白规范化，
// 并确认模型目录不会从 config.yaml 中隐式混入。
func TestLoadNestedConfig(t *testing.T) {
	cfg, err := config.Load(writeConfig(t, validConfig()))
	if err != nil {
		t.Fatal(err)
	}
	// 构造完整期望结构；DeepEqual 可同时捕获 mapstructure 标签错配、默认值缺失和多余填充。
	// 带空白的 host/database 期望值已按加载契约裁剪。
	want := config.Config{
		AppConfig: config.AppConfig{
			Server: config.ServerConfig{Host: "127.0.0.1", Port: 19090},
			Logger: config.LoggerConfig{Level: "debug", Path: "./logs/test.log", MaxSize: 12, MaxBackups: 3, MaxAge: 7, Compress: true},
			JWT:    config.JWTConfig{SecretKey: "0123456789abcdef0123456789abcdef"},
			APIKey: config.APIKeyConfig{UserRequestsPerMinute: 12},
			Token:  config.TokenConfig{SafetyRatio: 0.2},
			Usage:  config.UsageConfig{WriteTimeoutSeconds: 3},
		},
		DatabaseConfig: config.DatabaseConfig{
			Mysql: config.MysqlConfig{
				Username: "modelgate", Password: "db-password", Host: "127.0.0.1", Port: 3306,
				Database: "modelgate", MaxOpenConns: 25, MaxIdleConns: 10, ConnMaxLifetime: 300, ConnMaxIdleTime: 60,
			},
			Redis: config.RedisConfig{Host: "localhost", Port: 16379, DB: 2, PoolSize: 9},
		},
	}
	// 整个运行配置树必须与期望值完全一致，确保空白规范化只作用于预期字段且不改变其他取值。
	if !reflect.DeepEqual(cfg, &want) {
		t.Fatalf("nested configuration values or normalization changed: %+v", cfg)
	}
}

// TestLoadExpandsEnabledEnvReferences 验证 ${NAME} 形式的环境变量引用会被展开，
// 且被引用变量为空时按缺失处理并在启动阶段报错。
func TestLoadExpandsEnabledEnvReferences(t *testing.T) {
	t.Setenv("MODELGATE_TEST_DB_USER", "env-user")
	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "env-password")
	// 只把基线中的用户名和密码替换为显式引用，确保断言命中的是展开逻辑而非其他处理路径。
	input := validConfig()
	input = strings.Replace(input, "username: modelgate", "username: ${MODELGATE_TEST_DB_USER}", 1)
	input = strings.Replace(input, "password: db-password", "password: ${MODELGATE_TEST_DB_PASSWORD}", 1)
	cfg, err := config.Load(writeConfig(t, input))
	if err != nil {
		t.Fatal(err)
	}
	// 展开后的环境变量值应直接成为最终数据库凭据。
	if cfg.Mysql.Username != "env-user" || cfg.Mysql.Password != "env-password" {
		t.Fatal("environment references were not expanded")
	}

	// 引用存在但值为空串同样视为缺失；错误必须点名变量，避免带着空凭据静默启动。
	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "")
	if _, err := config.Load(writeConfig(t, input)); err == nil || !strings.Contains(err.Error(), "MODELGATE_TEST_DB_PASSWORD") {
		t.Fatalf("empty referenced env var should fail startup: %v", err)
	}
}

// TestLoadValidation 以表驱动方式覆盖必需字段缺失与未知字段拒绝，
// 并通过一次性精确替换基线片段确保每个子用例只改变一个配置契约。
func TestLoadValidation(t *testing.T) {
	base := validConfig()
	// old/new 对基线做精确替换，wantErr 约束失败原因而不仅要求 Load 返回错误。
	cases := []struct {
		name, old, new, wantErr string
	}{
		// 删除整个 jwt 分组后，缺少签名密钥必须在启动阶段被拒绝。
		{"missing jwt secret", "  jwt:\n    secret_key: \"0123456789abcdef0123456789abcdef\"\n", "", "jwt secret_key is required"},
		// api_key 下出现未声明字段时 UnmarshalExact 必须拒绝未知键，避免拼写错误被静默忽略。
		{"unknown field", "    user_requests_per_minute: 12", "    user_requests_per_minute: 12\n    admin_key: x", "admin_key"},
		// MySQL 主机只含空白时，经 TrimSpace 后应等同于缺失。
		{"mysql host missing", "host: \" 127.0.0.1 \"\n    port: 3306", "host: \"  \"\n    port: 3306", "mysql host"},
		// 空用户名不能用于建立数据库连接。
		{"mysql username missing", "username: modelgate", `username: ""`, "mysql username"},
		// 空密码同样违反必需数据库凭据契约。
		{"mysql password missing", "password: db-password", `password: ""`, "mysql password"},
		// 仅含空白的数据库名在去空白后应被拒绝。
		{"mysql database missing", `database: " modelgate "`, `database: " "`, "mysql database"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			content := strings.Replace(base, tc.old, tc.new, 1)
			// 替换未命中会退化成重复测试合法基线；提前失败防止用例因基线文本变化而失效。
			if content == base {
				t.Fatalf("test replacement did not change config for %q", tc.old)
			}
			_, err := config.Load(writeConfig(t, content))
			// 错误文本必须包含预期原因，避免其他无关校验失败掩盖目标分支。
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

// TestLoadAcceptsUnconstrainedValues 验证配置层只校验启动必需字段与模型目录不变量，
// 不对端口范围、密钥长度、限流、比例及连接池等运行参数施加额外取值限制。
func TestLoadAcceptsUnconstrainedValues(t *testing.T) {
	content := validConfig()
	// 按顺序将基线片段替换为越界或极端取值，未逐一校验替换是否命中；最终配置应被 Load 原样放行。
	replacements := [][2]string{
		// 短 JWT 密钥与超范围端口不在配置层做安全性或端口范围校验。
		{`secret_key: "0123456789abcdef0123456789abcdef"`, `secret_key: "short"`},
		{"port: 19090", "port: 70000"},
		// 限流 0、安全比例上限 1、写库超时 0 属于运行时语义选择，加载阶段不设边界。
		{"user_requests_per_minute: 12", "user_requests_per_minute: 0"},
		{"safety_ratio: 0.2", "safety_ratio: 1"},
		{"write_timeout_seconds: 3", "write_timeout_seconds: 0"},
		// MySQL/Redis 端口与连接池参数不限制范围（如 70000、0 或负值），连接可用性由后续建连阶段验证。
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
	// 全部替换完成后仍应加载成功，确保配置校验没有偷偷增加运行调参约束。
	if _, err := config.Load(writeConfig(t, content)); err != nil {
		t.Fatalf("unconstrained values must not fail startup: %v", err)
	}
}

// TestLoadModelsNormalizesRoutingFields 验证 model.json 中模型 ID、Provider 与上游模型去除首尾空白。
func TestLoadModelsNormalizesRoutingFields(t *testing.T) {
	input := validModelsJSON()
	// 三个参与目录查表与路由拼接的字段全部包裹空白；若遗漏任一字段，启动后匹配会失败。
	input = strings.Replace(input, `"id": "model-a"`, `"id": " model-a "`, 1)
	input = strings.Replace(input, `"provider": "test"`, `"provider": " test "`, 1)
	input = strings.Replace(input, `"upstream_model": "upstream-a"`, `"upstream_model": " upstream-a "`, 1)
	registry, err := config.LoadModels(writeModels(t, input))
	if err != nil {
		t.Fatal(err)
	}
	model := registry.Models[0]
	// 断言规范化结果不保留首尾空白，且不会把空白拼进上游请求或目录键。
	if model.ID != "model-a" || model.Provider != "test" || model.UpstreamModel != "upstream-a" {
		t.Fatalf("model routing fields were not trimmed: %+v", model)
	}
}

// TestLoadModelsRejectsInvalidRegistry 验证 model.json 的启动不变量：至少一个模型、ID 唯一、
// 预算字段为正且输出上限严格小于上下文窗口；本用例覆盖 context_window=0 与 max_output_tokens==context_window 边界。
func TestLoadModelsRejectsInvalidRegistry(t *testing.T) {
	base := validModelsJSON()
	// 在 models 列表插入第二个同 ID 但上游不同的模型，确保拒绝依据是 ID 重复而非整条记录相同。
	duplicateModel := strings.Replace(base, `"models": [
    {`, `"models": [
    {
      "id": "model-a",
      "provider": "test",
      "upstream_model": "upstream-b",
      "inputs": ["text"],
      "supports_tools": true,
      "context_window": 8192,
      "max_output_tokens": 1024,
      "output_limit_field": "max_tokens",
      "reasoning": {
        "off": { "thinking": { "type": "disabled" } },
        "low": { "thinking": { "type": "enabled" }, "reasoning_effort": "low" },
        "high": { "thinking": { "type": "enabled" }, "reasoning_effort": "high" },
        "max": { "thinking": { "type": "enabled" }, "reasoning_effort": "max" }
      }
    },
    {`, 1)
	// 清空模型列表，覆盖“至少开放一个聊天模型”的部署契约。
	noModels := strings.Replace(base, `  "models": [
    {
      "id": "model-a",
      "provider": "test",
      "upstream_model": "upstream-a",
      "inputs": ["text"],
      "supports_tools": true,
      "context_window": 8192,
      "max_output_tokens": 1024,
      "output_limit_field": "max_tokens",
      "temperature": { "min": 0, "max": 2 },
      "top_p": { "min": 0, "max": 1 },
      "stream_usage": false,
      "reasoning": {
        "off": { "thinking": { "type": "disabled" } },
        "low": { "thinking": { "type": "enabled" }, "reasoning_effort": "low" },
        "high": { "thinking": { "type": "enabled" }, "reasoning_effort": "high" },
        "max": { "thinking": { "type": "enabled" }, "reasoning_effort": "max" }
      }
    }
  ]`, `  "models": []`, 1)
	// 每个失败用例只破坏一项模型目录不变量，wantErr 锁定具体错误字段或原因。
	cases := []struct {
		name, content, wantErr string
	}{
		// 非正上下文窗口无法支撑预算计算，错误应指出 context_window 字段。
		{"invalid limits", strings.Replace(base, `"context_window": 8192`, `"context_window": 0`, 1), "context_window"},
		// 输出上限等于上下文窗口会挤占输入空间，边界条件 max_output_tokens == context_window 必须拒绝。
		{"output equals context window", strings.Replace(base, `"max_output_tokens": 1024`, `"max_output_tokens": 8192`, 1), "context_window"},
		// 重复模型 ID 会使路由和目录查找产生歧义，错误需包含 invalid or duplicated。
		{"duplicate model id", duplicateModel, "invalid or duplicated"},
		// 空模型列表违反至少一个聊天模型的启动约束。
		{"no models", noModels, "at least one chat model"},
		// 未知 JSON 字段必须被严格解码拒绝，防止配置拼写错误被静默忽略。
		{"unknown field", strings.Replace(base, `"context_window": 8192`, `"context_window": 8192, "extra": true`, 1), "extra"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if tc.content == base {
				t.Fatalf("test replacement did not change model JSON for %q", tc.name)
			}
			_, err := config.LoadModels(writeModels(t, tc.content))
			// 校验错误关键字以确认命中了对应不变量，而不是无关的 JSON 解码失败。
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

// TestLoadRejectsEmbeddedModels 验证 config.yaml 不再接受内嵌 models，防止与 model.json 形成第二配置来源。
func TestLoadRejectsEmbeddedModels(t *testing.T) {
	content := validConfig() + "models: []\n"
	if _, err := config.Load(writeConfig(t, content)); err == nil || !strings.Contains(err.Error(), "models") {
		t.Fatalf("embedded models key must be rejected, got %v", err)
	}
}

// TestLoadModelsRejectsIncompleteReasoning 验证每个模型自带的思考映射必须完整且只含规范模式。
// 缺失 off 会产生上游默认思考、未知旧档位会破坏前端控制的唯一语义，均须在启动阶段 fail-closed。
func TestLoadModelsRejectsIncompleteReasoning(t *testing.T) {
	base := validModelsJSON()
	cases := []struct {
		name, old, new, wantErr string
	}{
		{
			"missing off mapping",
			"        \"off\": { \"thinking\": { \"type\": \"disabled\" } },\n",
			"",
			`reasoning mode "off"`,
		},
		{
			"empty mode mapping",
			`"off": { "thinking": { "type": "disabled" } }`,
			`"off": {}`,
			`reasoning mode "off"`,
		},
		{
			"unknown mode",
			`"high":`,
			`"xhigh":`,
			`unsupported reasoning mode "xhigh"`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			content := strings.Replace(base, tc.old, tc.new, 1)
			if content == base {
				t.Fatalf("replacement did not change model config for %q", tc.old)
			}
			_, err := config.LoadModels(writeModels(t, content))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}
