// config_test.go 验证仓库默认 config.yaml 可通过严格解码与字段校验。

package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestLoadRepoConfig(t *testing.T) {
	cfg, err := Load(filepath.Join("..", "..", "config.yaml"))
	if err != nil {
		t.Fatalf("Load(config.yaml) failed: %v", err)
	}
	if cfg.APIKey.Secret == "" || cfg.APIKey.AdminKey == "" {
		t.Fatal("expected non-empty api_key.secret and api_key.admin_key")
	}
}

// TestLoadNestedConfig 验证字段提升后仍使用原有 YAML 分组、完整解码并严格拒绝拼写错误。
func TestLoadNestedConfig(t *testing.T) {
	const input = `app:
  server:
    host: " 127.0.0.1 "
    port: 19090
  log:
    level: debug
    path: ./logs/test.log
    max_size: 12
    max_backups: 3
    max_age: 7
    compress: true
  api_key:
    secret: " test-secret "
    admin_key: " test-admin-key "
database:
  redis:
    host: " localhost "
    port: 16379
    db: 2
    pool_size: 9
`
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(input), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	want := Config{
		AppConfig: AppConfig{
			Server: ServerConfig{Host: "127.0.0.1", Port: 19090},
			Logger: LoggerConfig{Level: "debug", Path: "./logs/test.log", MaxSize: 12, MaxBackups: 3, MaxAge: 7, Compress: true},
			APIKey: APIKeyConfig{Secret: "test-secret", AdminKey: "test-admin-key", RequestsPerMinute: 60},
		},
		DatabaseConfig: DatabaseConfig{
			Redis: RedisConfig{Host: "localhost", Port: 16379, DB: 2, PoolSize: 9},
		},
	}
	if *cfg != want {
		t.Fatal("nested configuration values or normalization changed")
	}

	for _, value := range []string{"12", "0", "-1"} {
		withLimit := strings.Replace(input, "  api_key:", "  api_key:\n    requests_per_minute: "+value, 1)
		if err := os.WriteFile(path, []byte(withLimit), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg, err := Load(path)
		if value == "12" {
			if err != nil || cfg.APIKey.RequestsPerMinute != 12 {
				t.Fatalf("requests_per_minute override failed: %v", err)
			}
		} else if err == nil || !strings.Contains(err.Error(), "requests_per_minute") {
			t.Fatalf("invalid requests_per_minute %s, got %v", value, err)
		}
	}

	for _, key := range []string{"", "   ", "admin key"} {
		invalid := strings.Replace(input, " test-admin-key ", key, 1)
		if err := os.WriteFile(path, []byte(invalid), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "admin_key") {
			t.Fatalf("invalid administrator token must be rejected, got %v", err)
		}
	}

	invalid := strings.Replace(input, "pool_size:", "pool_szie:", 1)
	if err := os.WriteFile(path, []byte(invalid), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "pool_szie") {
		t.Fatalf("unknown nested configuration field must be rejected, got %v", err)
	}
}
