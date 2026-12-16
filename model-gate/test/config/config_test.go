// config_test.go 验证仓库默认 config.yaml、环境变量覆盖和配置校验。
package config_test

import (
	"github.com/coustea/ModelGate/internal/config"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const testSecret = "0123456789abcdef0123456789abcdef"

func TestLoadRepoConfig(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", "")
	cfg, err := config.Load(filepath.Join("..", "..", "config.yaml"))
	if err != nil {
		t.Fatalf("config.Load(config.yaml) failed: %v", err)
	}
	if len(cfg.JWT.SecretKey) < 32 || cfg.APIKey.UserRequestsPerMinute != 60 {
		t.Fatalf("unexpected repo config: secret_len=%d rpm=%d", len(cfg.JWT.SecretKey), cfg.APIKey.UserRequestsPerMinute)
	}
}

func TestLoadNestedConfig(t *testing.T) {
	input := `app:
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
  jwt:
    secret_key: " ` + testSecret + ` "
  api_key:
    user_requests_per_minute: 12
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
	t.Setenv("MODELGATE_JWT_SECRET", "")

	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	want := config.Config{
		AppConfig: config.AppConfig{
			Server: config.ServerConfig{Host: "127.0.0.1", Port: 19090},
			Logger: config.LoggerConfig{Level: "debug", Path: "./logs/test.log", MaxSize: 12, MaxBackups: 3, MaxAge: 7, Compress: true},
			JWT:    config.JWTConfig{SecretKey: testSecret},
			APIKey: config.APIKeyConfig{UserRequestsPerMinute: 12},
		},
		DatabaseConfig: config.DatabaseConfig{
			Redis: config.RedisConfig{Host: "localhost", Port: 16379, DB: 2, PoolSize: 9},
		},
	}
	if *cfg != want {
		t.Fatal("nested configuration values or normalization changed")
	}
}

func TestJWTSecretEnvOverride(t *testing.T) {
	input := `app:
  server: {host: 127.0.0.1, port: 9090}
  log: {level: debug, path: ./logs/test.log, max_size: 1, max_backups: 0, max_age: 0, compress: false}
  jwt: {secret_key: "` + testSecret + `"}
  api_key: {user_requests_per_minute: 60}
database:
  redis: {host: 127.0.0.1, port: 6379, db: 0, pool_size: 0}
`
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(input), 0o600); err != nil {
		t.Fatal(err)
	}
	const envSecret = "fedcba9876543210fedcba9876543210"
	t.Setenv("MODELGATE_JWT_SECRET", "  "+envSecret+"  ")
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.JWT.SecretKey != envSecret {
		t.Fatalf("env secret was not applied: %q", cfg.JWT.SecretKey)
	}
}

func TestLoadValidation(t *testing.T) {
	base := `app:
  server: {host: 127.0.0.1, port: 9090}
  log: {level: debug, path: ./logs/test.log, max_size: 1, max_backups: 0, max_age: 0, compress: false}
  jwt: {secret_key: "` + testSecret + `"}
  api_key: {user_requests_per_minute: 60}
database:
  redis: {host: 127.0.0.1, port: 6379, db: 0, pool_size: 0}
`
	path := filepath.Join(t.TempDir(), "config.yaml")
	t.Setenv("MODELGATE_JWT_SECRET", "")

	cases := []struct {
		name, old, new, wantErr string
	}{
		{"short secret", `secret_key: "` + testSecret + `"`, `secret_key: "short"`, "jwt secret_key"},
		{"empty secret", `secret_key: "` + testSecret + `"`, `secret_key: ""`, "jwt secret_key"},
		{"zero rpm", `user_requests_per_minute: 60`, `user_requests_per_minute: 0`, "user_requests_per_minute"},
		{"negative rpm", `user_requests_per_minute: 60`, `user_requests_per_minute: -1`, "user_requests_per_minute"},
		{"unknown field", `user_requests_per_minute: 60`, "user_requests_per_minute: 60, admin_key: x", "admin_key"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			content := strings.Replace(base, tc.old, tc.new, 1)
			if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
				t.Fatal(err)
			}
			_, err := config.Load(path)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}
