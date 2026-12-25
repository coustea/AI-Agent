// Package config 定义网关运行配置、Provider 连接配置与模型目录结构，并负责严格读取与环境变量展开。
// config.yaml、provider.json 与 model.json 分别维护基础设施、渠道凭据与回答模型配置。
package config

import (
	"fmt"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/spf13/viper"
)

// Config 对应 config.yaml 的 app 与 database 两个顶层分组。
type Config struct {
	App      AppConfig      `mapstructure:"app"`
	Database DatabaseConfig `mapstructure:"database"`
}

// AppConfig 对应 app 分组：服务监听、JWT、日志、限流、Token 预算与 Usage 写库配置。
type AppConfig struct {
	Server ServerConfig `mapstructure:"server"`
	JWT    JWTConfig    `mapstructure:"jwt"`
	Log    LoggerConfig `mapstructure:"log"`
	APIKey APIKeyConfig `mapstructure:"api_key"`
	Token  TokenConfig  `mapstructure:"token"`
	Usage  UsageConfig  `mapstructure:"usage"`
}

// DatabaseConfig 对应 database 分组：MySQL 与 Redis 连接配置。
type DatabaseConfig struct {
	MySQL MySQLConfig `mapstructure:"mysql"`
	Redis RedisConfig `mapstructure:"redis"`
}

// ServerConfig 对应 app.server：HTTP 服务监听的主机与端口。
type ServerConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

// APIKeyConfig 对应 app.api_key：按用户维度生效的 API Key 请求限流配置。
type APIKeyConfig struct {
	UserRequestsPerMinute int `mapstructure:"user_requests_per_minute"`
}

// JWTConfig 对应 app.jwt：管理接口验签所需的外部身份系统 HS256 密钥。
type JWTConfig struct {
	SecretKey string `mapstructure:"secret_key"`
}

// TokenConfig 对应 app.token：Token 预算计算所需的全局安全比例。
type TokenConfig struct {
	SafetyRatio float64 `mapstructure:"safety_ratio"`
}

// UsageConfig 对应 app.usage：Usage/幂等写库的独立超时配置。
type UsageConfig struct {
	WriteTimeoutSeconds float64 `mapstructure:"write_timeout_seconds"`
}

// WriteTimeout 返回 Usage 写库超时时间。配置值按秒换算为 time.Duration，
// 默认值由 Load 注入。
func (c UsageConfig) WriteTimeout() time.Duration {
	// 先按秒转浮点再乘以 time.Second，支持小数秒配置且避免整数截断。
	return time.Duration(c.WriteTimeoutSeconds * float64(time.Second))
}

// LoggerConfig 对应 app.log：日志级别、输出文件路径与轮转保留策略。
type LoggerConfig struct {
	Level      string `mapstructure:"level"`
	Path       string `mapstructure:"path"`
	MaxSize    int    `mapstructure:"max_size"`
	MaxBackups int    `mapstructure:"max_backups"`
	MaxAge     int    `mapstructure:"max_age"`
	Compress   bool   `mapstructure:"compress"`
}

// MySQLConfig 对应 database.mysql：连接字段、连接池参数以及支持 ${NAME} 引用的凭据。
type MySQLConfig struct {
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

// RedisConfig 对应 database.redis：地址、库号与连接池大小。
type RedisConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	DB       int    `mapstructure:"db"`
	PoolSize int    `mapstructure:"pool_size"`
}

// envReferencePattern 只识别 ${NAME} 形式的显式环境变量引用，避免误改密钥中的普通 "$" 字符。
var envReferencePattern = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)\}`)

// expandEnvReferences 展开配置值中的 ${NAME} 引用。
// 已声明的引用必须能解析为非空环境变量；错误只包含变量名，绝不回显配置值或密钥。
// value 可以混合普通文本与多个引用，不解析 ${} 之外的其他占位语法；
// 任一引用缺失或为空都会拒绝整个配置值，并把所有缺失变量名聚合到一个错误中返回。
func expandEnvReferences(value string) (string, error) {
	// 收集全部缺失变量名后统一报错，便于一次补齐配置而不是逐个试错。
	var missing []string
	expanded := envReferencePattern.ReplaceAllStringFunc(value, func(reference string) string {
		// 表达式固定为 ${NAME}，切片去掉前缀 "${" 与后缀 "}" 得到变量名。
		name := reference[2 : len(reference)-1]
		resolved, ok := os.LookupEnv(name)
		// 未设置与空字符串都视为缺失，防止空凭据绕过启动校验。
		if !ok || resolved == "" {
			missing = append(missing, name)
			// 返回空占位即可：函数随后会因 missing 非空而报错，该替换结果不会被使用。
			return ""
		}
		return resolved
	})
	// 任一引用缺失都拒绝整个值，不把不完整的连接串或密钥交给下游连接与鉴权逻辑。
	if len(missing) > 0 {
		return "", fmt.Errorf("required environment variable is missing: %s", strings.Join(missing, ", "))
	}
	return expanded, nil
}

// resolveEnv 展开单个配置字段的 ${NAME} 引用，错误附带字段路径但不回显原值。
// 调用方仍可对展开结果做修剪、非空或格式校验，以保留该字段的语义约束。
func resolveEnv(field, value string) (string, error) {
	expanded, err := expandEnvReferences(value)
	if err != nil {
		return "", fmt.Errorf("%s: %w", field, err)
	}
	return expanded, nil
}

// trimmedRequired 去除首尾空白并拒绝空值，错误只包含字段标签，用于统一必填字符串校验。
func trimmedRequired(field, value string) (string, error) {
	trimmed := strings.TrimSpace(value)
	if trimmed == "" {
		return "", fmt.Errorf("%s is required", field)
	}
	return trimmed, nil
}

// normalize 去除服务监听地址首尾空白并拒绝空主机，保证后续地址拼接语义明确。
func (c *ServerConfig) normalize() error {
	host, err := trimmedRequired("server host", c.Host)
	if err != nil {
		return err
	}
	c.Host = host
	return nil
}

// normalize 展开 JWT 密钥的环境变量引用并去空白；空密钥直接阻止启动，错误不回显密钥内容。
func (c *JWTConfig) normalize() error {
	expanded, err := resolveEnv("jwt secret_key", c.SecretKey)
	if err != nil {
		return err
	}
	secret, err := trimmedRequired("jwt secret_key", expanded)
	if err != nil {
		return err
	}
	c.SecretKey = secret
	return nil
}

// validate 检查必填的日志级别与输出路径；轮转参数缺省时沿用 lumberjack 默认值。
func (c *LoggerConfig) validate() error {
	// 日志级别为空会让 zap 解析失败，输出路径为空会让 lumberjack 写入意外位置，两者都必须显式配置。
	if c.Level == "" {
		return fmt.Errorf("logger level is required")
	}
	if c.Path == "" {
		return fmt.Errorf("logger path is required")
	}
	return nil
}

// normalize 展开 MySQL 凭据的环境变量引用并检查必需连接字段。
// Host 与 Database 只去首尾空白；Username 展开后去空白并要求非空；
// Password 展开后仅拒绝全空白值，保留原始空白字符。只校验字段完整性，不检查网络可达性。
func (c *MySQLConfig) normalize() error {
	host, err := trimmedRequired("mysql host", c.Host)
	if err != nil {
		return err
	}
	c.Host = host
	// 用户名支持 ${NAME} 引用，展开后再次去空白并拒绝空用户名。
	expandedUser, err := resolveEnv("mysql username", c.Username)
	if err != nil {
		return err
	}
	if c.Username, err = trimmedRequired("mysql username", expandedUser); err != nil {
		return err
	}
	// 密码支持环境变量引用；错误只带变量名，不回显密码内容。
	expandedPassword, err := resolveEnv("mysql password", c.Password)
	if err != nil {
		return err
	}
	c.Password = expandedPassword
	// 保留展开后的原始空白，仅用 TrimSpace 判定是否为全空白密码。
	if strings.TrimSpace(c.Password) == "" {
		return fmt.Errorf("mysql password is required")
	}
	// 数据库名为空时拒绝启动，避免连接到默认库导致迁移位置不符预期。
	database, err := trimmedRequired("mysql database", c.Database)
	if err != nil {
		return err
	}
	c.Database = database
	return nil
}

// normalize 去除 Redis 主机首尾空白并拒绝空值，连通性由 Redis 客户端初始化时验证。
func (c *RedisConfig) normalize() error {
	host, err := trimmedRequired("redis host", c.Host)
	if err != nil {
		return err
	}
	c.Host = host
	return nil
}

// normalize 按 config.yaml 分组规范化并校验各配置组；不检查外部服务网络连通性。
func (c *Config) normalize() error {
	if err := c.App.Server.normalize(); err != nil {
		return err
	}
	if err := c.App.JWT.normalize(); err != nil {
		return err
	}
	if err := c.App.Log.validate(); err != nil {
		return err
	}
	if err := c.Database.MySQL.normalize(); err != nil {
		return err
	}
	return c.Database.Redis.normalize()
}

// Load 从指定文件通过 Viper 读取 config.yaml 并展开环境变量引用。
// 只校验必需运行配置字段；配置键集合由 UnmarshalExact 严格校验，
// 值类型按 viper 弱类型规则转换；不检查数据库、Redis 的外部连通性，也不读取 provider.json 或 model.json。
// path 由调用方指定，生产入口传入工作目录下的 config.yaml。
func Load(path string) (*Config, error) {
	// 每次加载使用独立实例，避免其他配置加载过程污染当前配置状态。
	v := viper.New()
	// 路径由调用方传入；默认值只覆盖可选调优项，必需字段仍由后续 normalize 强制。
	v.SetConfigFile(path)
	v.SetDefault("app.api_key.user_requests_per_minute", 60)
	v.SetDefault("app.token.safety_ratio", 0.05)
	v.SetDefault("app.usage.write_timeout_seconds", 5)

	// viper 负责读取文件并解析基础格式，文件缺失或语法错误在这里返回。
	if err := v.ReadInConfig(); err != nil {
		return nil, fmt.Errorf("read config: %w", err)
	}

	// UnmarshalExact 要求所有配置键都有对应字段，能尽早暴露拼写错误与过期字段。
	var cfg Config
	if err := v.UnmarshalExact(&cfg); err != nil {
		return nil, fmt.Errorf("decode config: %w", err)
	}

	// 规范化与必填校验按配置组拆分，保持错误文案与字段路径一致，错误不回显密钥值。
	if err := cfg.normalize(); err != nil {
		return nil, err
	}
	return &cfg, nil
}
