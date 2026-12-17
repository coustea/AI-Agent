// config_test.go 验证配置加载、环境变量展开、安全默认拒绝与 MySQL/Redis 校验。
package config_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

const testSecret = "3f8a1c7e5d2b9046a1e8c4f7b2d9036a"

func writeConfig(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func validConfig(secret string) string {
	return `app:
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
    secret_key: "` + secret + `"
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

func TestExampleConfigLoadsWithRequiredEnv(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", testSecret)
	t.Setenv("MODELGATE_MYSQL_USER", "modelgate")
	t.Setenv("MODELGATE_MYSQL_PASSWORD", "example-db-password")
	cfg, err := config.Load(filepath.Join("..", "..", "config.example.yaml"))
	if err != nil {
		t.Fatalf("config.example.yaml is not usable with documented env vars: %v", err)
	}
	if cfg.Mysql.Username != "modelgate" || cfg.Mysql.Password != "example-db-password" {
		t.Fatal("example config did not expand env placeholders")
	}
	if cfg.APIKey.UserRequestsPerMinute != 60 || cfg.Token.SafetyRatio != 0.05 || cfg.Usage.WriteTimeoutSeconds != 5 {
		t.Fatalf("unexpected example defaults: %+v %+v %+v", cfg.APIKey, cfg.Token, cfg.Usage)
	}
}

func TestLoadNestedConfig(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", "")
	cfg, err := config.Load(writeConfig(t, validConfig(testSecret)))
	if err != nil {
		t.Fatal(err)
	}
	want := config.Config{
		AppConfig: config.AppConfig{
			Server: config.ServerConfig{Host: "127.0.0.1", Port: 19090},
			Logger: config.LoggerConfig{Level: "debug", Path: "./logs/test.log", MaxSize: 12, MaxBackups: 3, MaxAge: 7, Compress: true},
			JWT:    config.JWTConfig{SecretKey: testSecret},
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
	if *cfg != want {
		t.Fatal("nested configuration values or normalization changed")
	}
}

func TestJWTSecretEnvOverride(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", "  fedcba9876543210abcd9876543210abcd  ")
	cfg, err := config.Load(writeConfig(t, validConfig(testSecret)))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.JWT.SecretKey != "fedcba9876543210abcd9876543210abcd" {
		t.Fatal("environment JWT secret was not applied")
	}
}

func TestLoadExpandsEnabledEnvReferences(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", "")
	t.Setenv("MODELGATE_TEST_JWT", "fedcba9876543210abcd9876543210abcd")
	t.Setenv("MODELGATE_TEST_DB_USER", "env-user")
	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "env-password")
	input := validConfig("${MODELGATE_TEST_JWT}")
	input = strings.Replace(input, "username: modelgate", "username: ${MODELGATE_TEST_DB_USER}", 1)
	input = strings.Replace(input, "password: db-password", "password: ${MODELGATE_TEST_DB_PASSWORD}", 1)
	cfg, err := config.Load(writeConfig(t, input))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.JWT.SecretKey != "fedcba9876543210abcd9876543210abcd" || cfg.Mysql.Username != "env-user" || cfg.Mysql.Password != "env-password" {
		t.Fatal("environment references were not expanded")
	}

	t.Setenv("MODELGATE_TEST_DB_PASSWORD", "")
	if _, err := config.Load(writeConfig(t, input)); err == nil || !strings.Contains(err.Error(), "MODELGATE_TEST_DB_PASSWORD") {
		t.Fatalf("empty referenced env var should fail startup: %v", err)
	}
}

func TestJWTSecretRejectsTemplatesAndWeakValues(t *testing.T) {
	t.Setenv("MODELGATE_JWT_SECRET", "")
	bad := []string{
		"short",
		"replace-this-with-a-random-secret-value-123456",
		"mentorly-local-dev-secret-9f4e2a8c7b1d6034a5e8f2c1b7d49012",
		"0123456789abcdef0123456789abcdef",
		strings.Repeat("a", 40),
		strings.Repeat("abc", 20),
	}
	for _, secret := range bad {
		if _, err := config.Load(writeConfig(t, validConfig(secret))); err == nil {
			t.Fatalf("weak JWT secret %q was accepted", secret)
		}
	}
	// 相同长度的随机形状十六进制值仍须通过。
	if err := config.ValidateJWTSecret(testSecret); err != nil {
		t.Fatalf("random-looking secret rejected: %v", err)
	}
}

func TestLoadValidation(t *testing.T) {
	base := validConfig(testSecret)
	t.Setenv("MODELGATE_JWT_SECRET", "")
	t.Setenv("MODELGATE_MISSING_JWT", "")
	cases := []struct {
		name, old, new, wantErr string
	}{
		{"short secret", `secret_key: "` + testSecret + `"`, `secret_key: "short"`, "jwt secret_key"},
		{"empty secret", `secret_key: "` + testSecret + `"`, `secret_key: ""`, "jwt secret_key"},
		{"zero rpm", "user_requests_per_minute: 12", "user_requests_per_minute: 0", "user_requests_per_minute"},
		{"negative rpm", "user_requests_per_minute: 12", "user_requests_per_minute: -1", "user_requests_per_minute"},
		{"zero safety ratio", "safety_ratio: 0.2", "safety_ratio: 0", "safety_ratio"},
		{"one safety ratio", "safety_ratio: 0.2", "safety_ratio: 1", "safety_ratio"},
		{"zero write timeout", "write_timeout_seconds: 3", "write_timeout_seconds: 0", "write_timeout_seconds"},
		{"unknown field", "    user_requests_per_minute: 12", "    user_requests_per_minute: 12\n    admin_key: x", "admin_key"},
		{"mysql host missing", "host: \" 127.0.0.1 \"\n    port: 3306", "host: \"  \"\n    port: 3306", "mysql host"},
		{"mysql port invalid", "port: 3306", "port: 70000", "mysql port"},
		{"mysql username missing", "username: modelgate", `username: ""`, "mysql username"},
		{"mysql password missing", "password: db-password", `password: ""`, "mysql password"},
		{"mysql database missing", `database: " modelgate "`, `database: " "`, "mysql database"},
		{"mysql max open zero", "max_open_conns: 25", "max_open_conns: 0", "max_open_conns"},
		{"mysql max open huge", "max_open_conns: 25", "max_open_conns: 100000", "max_open_conns"},
		{"mysql idle above open", "max_idle_conns: 10", "max_idle_conns: 30", "max_idle_conns"},
		{"mysql lifetime zero", "conn_max_lifetime: 300", "conn_max_lifetime: 0", "conn_max_lifetime"},
		{"mysql idle time zero", "conn_max_idle_time: 60", "conn_max_idle_time: 0", "conn_max_idle_time"},
		{"missing jwt env", `secret_key: "` + testSecret + `"`, `secret_key: "${MODELGATE_MISSING_JWT}"`, "MODELGATE_MISSING_JWT"},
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
