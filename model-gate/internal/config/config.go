// Package config 定义网关配置结构，并负责读取服务运行配置、展开环境变量引用。
// 模型目录与请求档案的启动不变量也在本包校验，Provider 连接配置由 LoadProviders 从独立 JSON 加载。
package config

import (
	"fmt"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/spf13/viper"
)

// ServerConfig 保存 HTTP 服务监听的主机与端口。
type ServerConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

// APIKeyConfig 保存按用户维度生效的 API Key 请求限流配置。
type APIKeyConfig struct {
	UserRequestsPerMinute int `mapstructure:"user_requests_per_minute"`
}

// JWTConfig 保存管理接口验签所需的外部身份系统 HS256 密钥。
type JWTConfig struct {
	SecretKey string `mapstructure:"secret_key"`
}

// TokenConfig 保存 Token 预算计算所需的全局安全比例。
type TokenConfig struct {
	SafetyRatio float64 `mapstructure:"safety_ratio"`
}

// UsageConfig 保存 Usage/幂等写库的独立超时配置。
type UsageConfig struct {
	WriteTimeoutSeconds float64 `mapstructure:"write_timeout_seconds"`
}

// WriteTimeout 返回 Usage 写库超时时间。配置值按秒换算为 time.Duration，
// 默认值由 Load 注入。
func (c UsageConfig) WriteTimeout() time.Duration {
	// 先按秒转浮点再乘以 time.Second，支持小数秒配置且避免整数截断。
	return time.Duration(c.WriteTimeoutSeconds * float64(time.Second))
}

// LoggerConfig 控制日志级别、输出文件路径与轮转保留策略。
type LoggerConfig struct {
	Level      string `mapstructure:"level"`
	Path       string `mapstructure:"path"`
	MaxSize    int    `mapstructure:"max_size"`
	MaxBackups int    `mapstructure:"max_backups"`
	MaxAge     int    `mapstructure:"max_age"`
	Compress   bool   `mapstructure:"compress"`
}

// MysqlConfig 保存 MySQL 连接字段、连接池参数以及支持 ${NAME} 引用的凭据。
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

// RedisConfig 保存 Redis 地址、库号与连接池大小。
type RedisConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	DB       int    `mapstructure:"db"`
	PoolSize int    `mapstructure:"pool_size"`
}

// AppConfig 汇总 app 分组下的服务、日志、鉴权、限流、Token 与 Usage 配置。
type AppConfig struct {
	Server ServerConfig `mapstructure:"server"`
	Logger LoggerConfig `mapstructure:"log"`
	JWT    JWTConfig    `mapstructure:"jwt"`
	APIKey APIKeyConfig `mapstructure:"api_key"`
	Token  TokenConfig  `mapstructure:"token"`
	Usage  UsageConfig  `mapstructure:"usage"`
}

// DatabaseConfig 汇总 database 分组下的 MySQL 与 Redis 连接配置。
type DatabaseConfig struct {
	Mysql MysqlConfig `mapstructure:"mysql"`
	Redis RedisConfig `mapstructure:"redis"`
}

// Config 通过组合直接提供各模块配置，标签保留配置文件中的 app/database 分组。
// 回答模型与请求档案与运行配置位于同一文件，读一份配置即可知道开放了哪些模型。
type Config struct {
	AppConfig      `mapstructure:"app"`
	DatabaseConfig `mapstructure:"database"`
	Models         []ModelSpec             `mapstructure:"models"`
	Profiles       map[string]ModelProfile `mapstructure:"profiles"`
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

// resolveMySQL 展开连接凭据中的环境变量并检查必需连接字段。
// Host 与 Database 只去首尾空白，Username 展开后去空白并要求非空；
// Password 展开后仅拒绝全空白值，保留原始空白字符。只校验字段完整性，不检查网络可达性。
func resolveMySQL(cfg *MysqlConfig) error {
	// 主机与库名去掉首尾空白，避免拼 DSN 时带入不可见字符。
	cfg.Host = strings.TrimSpace(cfg.Host)
	cfg.Database = strings.TrimSpace(cfg.Database)
	// host 是连接必需项，缺失时直接报错，不等待建立连接才失败。
	if cfg.Host == "" {
		return fmt.Errorf("mysql host is required")
	}
	// 用户名支持 ${NAME} 引用，展开后再次去空白并拒绝空用户名。
	expandedUser, err := expandEnvReferences(cfg.Username)
	if err != nil {
		return fmt.Errorf("mysql username: %w", err)
	}
	cfg.Username = strings.TrimSpace(expandedUser)
	if cfg.Username == "" {
		return fmt.Errorf("mysql username is required")
	}
	// 密码支持环境变量引用；错误只带变量名，不回显密码内容。
	expanded, err := expandEnvReferences(cfg.Password)
	if err != nil {
		return fmt.Errorf("mysql password: %w", err)
	}
	// 保留展开后的原始空白，仅用 TrimSpace 判定是否为全空白密码。
	cfg.Password = expanded
	if strings.TrimSpace(cfg.Password) == "" {
		return fmt.Errorf("mysql password is required")
	}
	// 数据库名为空时拒绝启动，避免连接到默认库导致迁移位置不符预期。
	if cfg.Database == "" {
		return fmt.Errorf("mysql database is required")
	}
	return nil
}

// Load 从指定文件读取配置并展开环境变量引用。
// 只校验必需配置字段与模型目录启动不变量；配置键集合由 UnmarshalExact 严格校验，
// 值类型按 viper 弱类型规则转换；不检查数据库、Redis 的外部连通性，也不读取 provider.json。
// path 由调用方指定，生产入口传入工作目录下的 config.yaml。
func Load(path string) (*Config, error) {
	// 每次加载使用独立实例，避免其他配置加载过程污染当前配置状态。
	v := viper.New()
	// 路径由调用方传入；默认值只覆盖可选调优项，必需字段仍由后续校验强制。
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

	// 规范化供地址拼接使用的服务器字段。
	server := &cfg.Server
	server.Host = strings.TrimSpace(server.Host)
	// 监听主机为空会让后续地址拼接与绑定语义不明确，必须在启动阶段拒绝。
	if server.Host == "" {
		return nil, fmt.Errorf("server host is required")
	}

	// JWT 密钥支持 ${NAME} 引用；展开后去空白并拒绝空密钥，错误不会回显密钥内容。
	expandedJWT, err := expandEnvReferences(cfg.JWT.SecretKey)
	if err != nil {
		return nil, fmt.Errorf("jwt secret_key: %w", err)
	}
	cfg.JWT.SecretKey = strings.TrimSpace(expandedJWT)
	if cfg.JWT.SecretKey == "" {
		return nil, fmt.Errorf("jwt secret_key is required")
	}
	// 在外部资源初始化前校验模型目录与请求档案，配置不完整时直接中止启动。
	if err := validateModels(&cfg); err != nil {
		return nil, err
	}

	// 日志级别与输出路径是必需项，其余轮转参数缺省时沿用 lumberjack 默认值。
	logCfg := &cfg.Logger
	if logCfg.Level == "" {
		return nil, fmt.Errorf("logger level is required")
	}
	if logCfg.Path == "" {
		return nil, fmt.Errorf("logger path is required")
	}

	// MySQL 凭据在这里展开并校验完整性，网络连通性留给后续初始化阶段检查。
	if err := resolveMySQL(&cfg.Mysql); err != nil {
		return nil, err
	}

	// Redis 主机去空白后不可为空，连通性由 Redis 客户端初始化时验证。
	redisCfg := &cfg.Redis
	redisCfg.Host = strings.TrimSpace(redisCfg.Host)
	if redisCfg.Host == "" {
		return nil, fmt.Errorf("redis host is required")
	}

	return &cfg, nil
}
