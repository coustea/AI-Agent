// Package config 定义网关配置结构，并负责读取和校验服务运行配置。
package config

import (
	"fmt"
	"os"
	"strings"

	"github.com/spf13/viper"
)

type ServerConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}
type APIKeyConfig struct {
	UserRequestsPerMinute int `mapstructure:"user_requests_per_minute"`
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

// Load 从指定文件读取配置，严格解码并校验服务器、日志和 Redis 配置。
// 成功时返回统一配置指针，失败时返回包含具体原因的错误。
func Load(path string) (*Config, error) {
	// 每次加载使用独立实例，避免其他配置加载过程污染当前配置状态。
	v := viper.New()
	v.SetConfigFile(path)
	v.SetDefault("app.api_key.user_requests_per_minute", 60)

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
	if secret := strings.TrimSpace(os.Getenv("MODELGATE_JWT_SECRET")); secret != "" {
		jwtCfg.SecretKey = secret
	}
	jwtCfg.SecretKey = strings.TrimSpace(jwtCfg.SecretKey)
	if len(jwtCfg.SecretKey) < 32 {
		return nil, fmt.Errorf("jwt secret_key must be at least 32 bytes")
	}

	apiKeyCfg := &cfg.APIKey
	if apiKeyCfg.UserRequestsPerMinute <= 0 {
		return nil, fmt.Errorf("api key user_requests_per_minute must be greater than zero")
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
