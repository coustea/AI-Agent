package config

import (
	"fmt"
	"strings"

	"github.com/spf13/viper"
)

type ServerConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

type LoggerConfig struct {
	Level      string `mapstructure:"level"`
	Path       string `mapstructure:"path"`
	MaxSize    int    `mapstructure:"max_size"`
	MaxBackups int    `mapstructure:"max_backups"`
	MaxAge     int    `mapstructure:"max_age"`
	Compress   bool   `mapstructure:"compress"`
}

type AppConfig struct {
	Server ServerConfig `mapstructure:"server"`
	Logger LoggerConfig `mapstructure:"log"`
}

type Config struct {
	App AppConfig `mapstructure:"app"`
}

func Load(path string) (*Config, error) {
	v := viper.New()
	v.SetConfigFile(path)

	if err := v.ReadInConfig(); err != nil {
		return nil, fmt.Errorf("read config: %w", err)
	}

	var cfg Config
	// 配置项拼错时在启动阶段报错，避免悄悄采用零值。
	if err := v.UnmarshalExact(&cfg); err != nil {
		return nil, fmt.Errorf("decode config: %w", err)
	}

	server := &cfg.App.Server
	server.Host = strings.TrimSpace(server.Host)

	if server.Host == "" {
		return nil, fmt.Errorf("server host is required")
	}

	if server.Port < 1 || server.Port > 65535 {
		return nil, fmt.Errorf("server port must be between 1 and 65535")
	}

	logCfg := &cfg.App.Logger
	if logCfg.Level == "" {
		return nil, fmt.Errorf("logger level is required")
	}
	if logCfg.Path == "" {
		return nil, fmt.Errorf("logger path is required")
	}
	if logCfg.MaxSize <= 0 {
		return nil, fmt.Errorf("logger max_size must be greater than zero")
	}
	if logCfg.MaxBackups < 0 {
		return nil, fmt.Errorf("logger max_backups must be greater than or equal to zero")
	}
	if logCfg.MaxAge < 0 {
		return nil, fmt.Errorf("logger max_age must be greater than or equal to zero")
	}

	return &cfg, nil
}
