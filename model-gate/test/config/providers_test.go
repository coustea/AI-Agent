// providers_test.go 验证 internal/config 的 Provider 连接配置读取契约：JSON 字段解码与 base_url 去空白、
// API Key 环境变量展开及缺失报错，以及 Provider 名称去空白与规范化后重名拒绝。
package config_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

// writeProviderFile 将给定 Provider JSON 写入测试独占的临时目录并返回路径；
// 以 0600 权限保存测试占位密钥，文件随 t.TempDir 自动清理。
func writeProviderFile(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "provider.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// TestLoadProvidersDeclaresConnections 验证连接字段、空 Key 与环境变量密钥展开。
func TestLoadProvidersDeclaresConnections(t *testing.T) {
	// local 覆盖允许空 API Key 的无鉴权本地端点及 base_url 首尾空白规范化；
	// remote 覆盖 ${VAR} 密钥展开和可选 session_header 原样保留。
	path := writeProviderFile(t, `{
	  "local": {"base_url": " http://127.0.0.1:8080/v1 ", "api_key": ""},
	  "remote": {"base_url": "https://upstream.test/v1", "api_key": "${REMOTE_PROVIDER_KEY}", "session_header": "x-opencode-session"}
	}`)
	// 环境变量必须在 LoadProviders 前设置，t.Setenv 会在用例结束后自动恢复。
	t.Setenv("REMOTE_PROVIDER_KEY", "resolved-secret")
	providers, err := config.LoadProviders(path)
	if err != nil {
		t.Fatal(err)
	}
	// 本地 Provider 必须保留空 Key，同时裁剪 base_url 两侧空白，避免拼接出非法上游地址。
	if providers["local"].APIKey != "" || providers["local"].BaseURL != "http://127.0.0.1:8080/v1" {
		t.Fatalf("unexpected local provider: %+v", providers["local"])
	}
	// 远端 Provider 的占位符必须替换为环境变量值，且自定义会话头字段不得在解码中丢失。
	if providers["remote"].APIKey != "resolved-secret" || providers["remote"].SessionHeader != "x-opencode-session" {
		t.Fatalf("unexpected remote provider: %+v", providers["remote"])
	}
}

// TestLoadProvidersRequiresReferencedEnv 验证声明的环境变量缺失时在启动阶段报错。
func TestLoadProvidersRequiresReferencedEnv(t *testing.T) {
	// api_key 只引用未设置的环境变量；缺失时必须立即失败并指出变量名，避免带着空凭据请求上游。
	path := writeProviderFile(t, `{"remote":{"base_url":"https://upstream.test/v1","api_key":"${MODELGATE_TEST_MISSING_PROVIDER_KEY}"}}`)
	if _, err := config.LoadProviders(path); err == nil || !strings.Contains(err.Error(), "MODELGATE_TEST_MISSING_PROVIDER_KEY") {
		t.Fatalf("expected missing environment variable error, got %v", err)
	}
}

// TestLoadProvidersNormalizesNames 验证 Provider 名称去空白、拒绝空名与去空白后的重名冲突。
func TestLoadProvidersNormalizesNames(t *testing.T) {
	t.Run("trimmed name becomes route key", func(t *testing.T) {
		// JSON 键带空白，加载后应以规范化名称作为唯一路由键，不能同时保留原始键。
		path := writeProviderFile(t, `{" remote ":{"base_url":"https://upstream.test/v1","api_key":""}}`)
		providers, err := config.LoadProviders(path)
		if err != nil {
			t.Fatal(err)
		}
		// 断言存在 "remote" 且映射长度恰为 1，可同时排除未裁剪与重复写入两种错误。
		if _, exists := providers["remote"]; !exists || len(providers) != 1 {
			t.Fatalf("provider name was not trimmed: %+v", providers)
		}
	})
	// wantErr 锁定具体失败原因：全空白名称与规范化后碰撞必须在启动阶段拒绝。
	for _, tc := range []struct {
		name, body, wantErr string
	}{
		// 仅含空白的名称裁剪后为空，不能作为模型路由键。
		{"blank name", `{"   ":{"base_url":"https://upstream.test/v1"}}`, "provider name is required"},
		// 两个原始键裁剪后同为 remote，必须报重名而非由 map 遍历顺序随机覆盖。
		{"trimmed name collision", `{"remote":{"base_url":"https://a.test/v1"}," remote ":{"base_url":"https://b.test/v1"}}`, "duplicated"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// 错误文本必须包含期望原因，避免其他 JSON 解码错误被误认为名称校验生效。
			if _, err := config.LoadProviders(writeProviderFile(t, tc.body)); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}
