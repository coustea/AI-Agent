// providers_test.go 验证 internal/config 的 provider.json 加载契约：
// base_url + api_key 严格解码、环境变量展开、允许空 Key、名称规范化与重名拒绝，以及仅校验活跃厂商。
package config_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

// writeProviderFile 将给定 JSON 写入测试独占的临时目录并返回路径。
func writeProviderFile(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "provider.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// TestLoadProvidersExpandsEnvAndAllowsEmptyKey 验证环境变量展开与空 api_key 本地端点支持。
func TestLoadProvidersExpandsEnvAndAllowsEmptyKey(t *testing.T) {
	path := writeProviderFile(t, `{
	  "local": { "base_url": " http://127.0.0.1:8080/v1 ", "api_key": "" },
	  "remote": { "base_url": "${REMOTE_BASE_URL}", "api_key": "${REMOTE_PROVIDER_KEY}" }
	}`)
	t.Setenv("REMOTE_BASE_URL", "https://api.example.com/v1")
	t.Setenv("REMOTE_PROVIDER_KEY", "resolved-secret")
	providers, err := config.LoadProviders(path, []string{"local", "remote"})
	if err != nil {
		t.Fatal(err)
	}
	if providers["local"].BaseURL != "http://127.0.0.1:8080/v1" || providers["local"].APIKey != "" {
		t.Fatalf("unexpected local provider: %+v", providers["local"])
	}
	if providers["remote"].BaseURL != "https://api.example.com/v1" || providers["remote"].APIKey != "resolved-secret" {
		t.Fatalf("unexpected remote provider: %+v", providers["remote"])
	}
}

// TestLoadProvidersValidation 验证缺失 env、非法/缺失 base_url、未知字段与厂商名冲突都会被拒绝。
func TestLoadProvidersValidation(t *testing.T) {
	for _, tc := range []struct {
		name, body, wantErr string
	}{
		{"missing env", `{"remote":{"base_url":"https://a.test/v1","api_key":"${MODELGATE_TEST_MISSING_PROVIDER_KEY}"}}`, "MODELGATE_TEST_MISSING_PROVIDER_KEY"},
		{"missing base_url", `{"remote":{"api_key":""}}`, "base_url is required"},
		{"invalid base_url", `{"remote":{"base_url":"ftp://bad","api_key":""}}`, "invalid base_url"},
		{"unknown legacy field", `{"remote":{"base_url":"https://a.test/v1","api_key":"","session_header":"x-s"}}`, "session_header"},
		{"blank name", `{"   ":{"base_url":"https://a.test/v1","api_key":""}}`, "provider name is required"},
		{"trimmed name collision", `{"remote":{"base_url":"https://a.test/v1","api_key":""}," remote ":{"base_url":"https://b.test/v1","api_key":""}}`, "duplicated"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := config.LoadProviders(writeProviderFile(t, tc.body), []string{"remote"}); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

// TestLoadProvidersRequiresActiveProvider 验证活跃厂商集合为空时拒绝返回空映射。
func TestLoadProvidersRequiresActiveProvider(t *testing.T) {
	path := writeProviderFile(t, `{"local": {"base_url": "http://127.0.0.1:8080/v1", "api_key": ""}}`)
	if _, err := config.LoadProviders(path, nil); err == nil || !strings.Contains(err.Error(), "at least one active provider") {
		t.Fatalf("expected active provider error, got %v", err)
	}
}

// TestLoadProvidersSkipsUnreferencedProviders 验证未被 model.json 引用的厂商不会校验 base_url 或展开 env。
func TestLoadProvidersSkipsUnreferencedProviders(t *testing.T) {
	path := writeProviderFile(t, `{
	  " local ": { "base_url": "http://127.0.0.1:8080/v1", "api_key": "" },
	  "unused": { "base_url": "invalid", "api_key": "${MODELGATE_UNUSED_MISSING_KEY}" }
	}`)
	providers, err := config.LoadProviders(path, []string{"local"})
	if err != nil {
		t.Fatalf("unreferenced provider should not fail startup: %v", err)
	}
	if _, ok := providers["local"]; !ok || len(providers) != 1 {
		t.Fatalf("expected only active provider local, got %+v", providers)
	}
}
