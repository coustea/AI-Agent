// Package config 定义网关配置结构，并负责读取和校验服务运行配置。
package config

import (
	"fmt"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/spf13/viper"
)

type ServerConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}
type APIKeyConfig struct {
	UserRequestsPerMinute int `mapstructure:"user_requests_per_minute"`
}

// TokenConfig 保存 Token 预算计算所需的全局安全比例。
type TokenConfig struct {
	SafetyRatio float64 `mapstructure:"safety_ratio"`
}

// UsageConfig 保存 Usage/幂等写库的独立超时配置。
type UsageConfig struct {
	WriteTimeoutSeconds float64 `mapstructure:"write_timeout_seconds"`
}

// WriteTimeout 返回 Usage 写库超时时间。
func (c UsageConfig) WriteTimeout() time.Duration {
	return time.Duration(c.WriteTimeoutSeconds * float64(time.Second))
}

type JWTConfig struct {
	SecretKey string `mapstructure:"secret_key"`
}
type LoggerConfig struct {
	Level      string `mapstructure:"level"`
	Path       string `mapstructure:"path"`
	MaxSize    int    `mapstructure:"max_size"`
	MaxBackups int    `mapstructure:"max_backups"`
	MaxAge     int    `mapstructure:"max_age"`
	Compress   bool   `mapstructure:"compress"`
}

type MysqlConfig struct {
	Username        string `mapstructure:"username"`
	Password        string `mapstructure:"password"`
	Host            string `mapstructure:"host"`
	Port            int    `mapstructure:"port"`
	Database        string `mapstructure:"database"`
	MaxOpenConns    int    `mapstructure:"max_open_conns"`
	MaxIdleConns    int    `mapstructure:"max_idle_conns"`
	ConnMaxLifetime int    `mapstructure:"conn_max_lifetime"`
	ConnMaxIdleTime int    `mapstructure:"conn_max_idle_time"`
}

const (
	maxMySQLPoolSize      = 1024
	maxMySQLConnectionAge = 24 * time.Hour
)

type RedisConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	DB       int    `mapstructure:"db"`
	PoolSize int    `mapstructure:"pool_size"`
}

type AppConfig struct {
	Server ServerConfig `mapstructure:"server"`
	Logger LoggerConfig `mapstructure:"log"`
	JWT    JWTConfig    `mapstructure:"jwt"`
	APIKey APIKeyConfig `mapstructure:"api_key"`
	Token  TokenConfig  `mapstructure:"token"`
	Usage  UsageConfig  `mapstructure:"usage"`
}

type DatabaseConfig struct {
	Mysql MysqlConfig `mapstructure:"mysql"`
	Redis RedisConfig `mapstructure:"redis"`
}

// Config 通过组合直接提供各模块配置，标签保留配置文件中的 app/database 分组。
type Config struct {
	AppConfig      `mapstructure:"app"`
	DatabaseConfig `mapstructure:"database"`
}

// envReferencePattern 只识别 ${NAME} 形式的显式环境变量引用，避免误改密钥中的普通 "$" 字符。
var envReferencePattern = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)\}`)

// expandEnvReferences 展开配置值中的 ${NAME} 引用。
// 已声明的引用必须能解析为非空环境变量；错误只包含变量名，绝不回显配置值或密钥。
func expandEnvReferences(value string) (string, error) {
	var missing []string
	expanded := envReferencePattern.ReplaceAllStringFunc(value, func(reference string) string {
		name := reference[2 : len(reference)-1]
		resolved, ok := os.LookupEnv(name)
		if !ok || resolved == "" {
			missing = append(missing, name)
			return ""
		}
		return resolved
	})
	if len(missing) > 0 {
		return "", fmt.Errorf("required environment variable is missing: %s", strings.Join(missing, ", "))
	}
	return expanded, nil
}

// ValidateJWTSecret 拒绝过短、可预测和明显来自示例/模板的 HS256 密钥。
// 随机性的判断无法从单个字符串证明，这里用长度、字符种类、最小周期和公开占位词做启动期最低门槛。
func ValidateJWTSecret(secret string) error {
	if len(secret) < 32 {
		return fmt.Errorf("jwt secret_key must be at least 32 bytes")
	}
	lower := strings.ToLower(secret)
	for _, marker := range []string{
		"changeme", "change-me", "change_me", "replace", "example", "default",
		"placeholder", "your-secret", "your_secret", "your-jwt", "your_jwt",
		"jwt-secret", "jwt_secret", "secret-key", "secret_key", "password",
		"local-dev", "local_dev", "development", "dev-secret", "dev_secret",
		"test-secret", "test_secret", "modelgate",
	} {
		if strings.Contains(lower, marker) {
			return fmt.Errorf("jwt secret_key must be a random secret, not a template or example value")
		}
	}
	distinct := make(map[rune]struct{})
	classes := 0
	hasLower, hasUpper, hasDigit, hasOther := false, false, false, false
	for _, r := range secret {
		distinct[r] = struct{}{}
		switch {
		case r >= 'a' && r <= 'z':
			hasLower = true
		case r >= 'A' && r <= 'Z':
			hasUpper = true
		case r >= '0' && r <= '9':
			hasDigit = true
		default:
			hasOther = true
		}
	}
	for _, present := range []bool{hasLower, hasUpper, hasDigit, hasOther} {
		if present {
			classes++
		}
	}
	if len(distinct) < 8 || classes < 2 {
		return fmt.Errorf("jwt secret_key has insufficient character diversity")
	}
	// 类似 0123456789abcdef0123456789abcdef 的重复模板虽然长度足够，也不具备随机性。
	for period := 1; period <= len(secret)/2; period++ {
		if len(secret)%period != 0 {
			continue
		}
		if strings.Repeat(secret[:period], len(secret)/period) == secret {
			return fmt.Errorf("jwt secret_key must not be a repeated pattern")
		}
	}
	return nil
}

// validateMySQL 校验连接身份和连接池边界，阻止无上限连接池或缺失凭据到启动连接阶段才失败。
func validateMySQL(cfg *MysqlConfig) error {
	cfg.Host = strings.TrimSpace(cfg.Host)
	cfg.Database = strings.TrimSpace(cfg.Database)
	if cfg.Host == "" {
		return fmt.Errorf("mysql host is required")
	}
	if cfg.Port < 1 || cfg.Port > 65535 {
		return fmt.Errorf("mysql port must be between 1 and 65535")
	}
	expandedUser, err := expandEnvReferences(cfg.Username)
	if err != nil {
		return fmt.Errorf("mysql username: %w", err)
	}
	cfg.Username = strings.TrimSpace(expandedUser)
	if cfg.Username == "" {
		return fmt.Errorf("mysql username is required")
	}
	expanded, err := expandEnvReferences(cfg.Password)
	if err != nil {
		return fmt.Errorf("mysql password: %w", err)
	}
	cfg.Password = expanded
	if strings.TrimSpace(cfg.Password) == "" {
		return fmt.Errorf("mysql password is required")
	}
	if cfg.Database == "" {
		return fmt.Errorf("mysql database is required")
	}
	if cfg.MaxOpenConns < 1 || cfg.MaxOpenConns > maxMySQLPoolSize {
		return fmt.Errorf("mysql max_open_conns must be between 1 and %d", maxMySQLPoolSize)
	}
	if cfg.MaxIdleConns < 0 || cfg.MaxIdleConns > cfg.MaxOpenConns {
		return fmt.Errorf("mysql max_idle_conns must be between 0 and max_open_conns")
	}
	if cfg.ConnMaxLifetime <= 0 || time.Duration(cfg.ConnMaxLifetime)*time.Second > maxMySQLConnectionAge {
		return fmt.Errorf("mysql conn_max_lifetime must be between 1 and %d seconds", int(maxMySQLConnectionAge/time.Second))
	}
	if cfg.ConnMaxIdleTime <= 0 || time.Duration(cfg.ConnMaxIdleTime)*time.Second > maxMySQLConnectionAge {
		return fmt.Errorf("mysql conn_max_idle_time must be between 1 and %d seconds", int(maxMySQLConnectionAge/time.Second))
	}
	return nil
}

// Load 从指定文件读取配置，严格解码并校验服务器、日志和 Redis 配置。
// 成功时返回统一配置指针，失败时返回包含具体原因的错误。
func Load(path string) (*Config, error) {
	// 每次加载使用独立实例，避免其他配置加载过程污染当前配置状态。
	v := viper.New()
	v.SetConfigFile(path)
	v.SetDefault("app.api_key.user_requests_per_minute", 60)
	v.SetDefault("app.token.safety_ratio", 0.05)
	v.SetDefault("app.usage.write_timeout_seconds", 5)

	if err := v.ReadInConfig(); err != nil {
		return nil, fmt.Errorf("read config: %w", err)
	}

	var cfg Config
	// 配置项拼错时在启动阶段报错，避免悄悄采用零值。
	if err := v.UnmarshalExact(&cfg); err != nil {
		return nil, fmt.Errorf("decode config: %w", err)
	}

	// 直接修改配置中的服务器字段，确保调用方拿到的是去除首尾空白后的地址。
	server := &cfg.Server
	server.Host = strings.TrimSpace(server.Host)

	if server.Host == "" {
		return nil, fmt.Errorf("server host is required")
	}

	// 禁止端口 0 的随机监听行为，让实际监听端口始终与配置一致。
	if server.Port < 1 || server.Port > 65535 {
		return nil, fmt.Errorf("server port must be between 1 and 65535")
	}

	jwtCfg := &cfg.JWT
	expandedSecret, err := expandEnvReferences(jwtCfg.SecretKey)
	if err != nil {
		return nil, fmt.Errorf("jwt secret_key: %w", err)
	}
	jwtCfg.SecretKey = expandedSecret
	if secret := strings.TrimSpace(os.Getenv("MODELGATE_JWT_SECRET")); secret != "" {
		jwtCfg.SecretKey = secret
	}
	jwtCfg.SecretKey = strings.TrimSpace(jwtCfg.SecretKey)
	if err := ValidateJWTSecret(jwtCfg.SecretKey); err != nil {
		return nil, err
	}

	apiKeyCfg := &cfg.APIKey
	if apiKeyCfg.UserRequestsPerMinute <= 0 {
		return nil, fmt.Errorf("api key user_requests_per_minute must be greater than zero")
	}

	// 安全比例必须严格位于 (0,1) 区间，否则输入预算公式没有意义。
	if ratio := cfg.Token.SafetyRatio; !(ratio > 0 && ratio < 1) {
		return nil, fmt.Errorf("token safety_ratio must be between 0 and 1")
	}
	// Usage 写库超时必须有界且为正数，避免同步写库无限阻塞 SSE。
	if cfg.Usage.WriteTimeoutSeconds <= 0 {
		return nil, fmt.Errorf("usage write_timeout_seconds must be greater than zero")
	}

	// 这里检查日志配置的必填值；日志级别名称是否合法由日志初始化时解析。
	logCfg := &cfg.Logger
	if logCfg.Level == "" {
		return nil, fmt.Errorf("logger level is required")
	}
	if logCfg.Path == "" {
		return nil, fmt.Errorf("logger path is required")
	}
	// 文件大小必须为正数，备份数量和保留天数允许为 0，但不能使用负数。
	if logCfg.MaxSize <= 0 {
		return nil, fmt.Errorf("logger max_size must be greater than zero")
	}
	if logCfg.MaxBackups < 0 {
		return nil, fmt.Errorf("logger max_backups must be greater than or equal to zero")
	}
	if logCfg.MaxAge < 0 {
		return nil, fmt.Errorf("logger max_age must be greater than or equal to zero")
	}

	if err := validateMySQL(&cfg.Mysql); err != nil {
		return nil, err
	}

	// 在创建连接池之前验证 Redis 地址和取值范围，让配置错误尽早暴露。
	redisCfg := &cfg.Redis
	redisCfg.Host = strings.TrimSpace(redisCfg.Host)
	if redisCfg.Host == "" {
		return nil, fmt.Errorf("redis host is required")
	}
	if redisCfg.Port < 1 || redisCfg.Port > 65535 {
		return nil, fmt.Errorf("redis port must be between 1 and 65535")
	}
	// 数据库编号从 0 开始，此处只检查非负，服务端是否支持该编号由连接检查确认。
	if redisCfg.DB < 0 {
		return nil, fmt.Errorf("redis db must be a non-negative integer")
	}
	// 连接池大小为 0 时保留客户端默认配置，只有负数被视为配置错误。
	if redisCfg.PoolSize < 0 {
		return nil, fmt.Errorf("redis pool_size must be a non-negative integer")
	}

	// 返回统一配置的指针，初始化其他组件时可直接传递，无需再次取地址。
	return &cfg, nil
}
