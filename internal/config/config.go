package config

import (
	"fmt"
	"strings"

	"github.com/spf13/viper"
)

type ServerConfig struct {
	Host    string `mapstructure:"host"`
	Port    int    `mapstructure:"port"`
	Timeout int    `mapstructure:"timeout"`
}

type AppConfig struct {
	Server ServerConfig `mapstructure:"server"`
}

type Config struct {
	App AppConfig `mapstructure:"app"`
}

// Load 加载系统配置。
func Load(path string) (*Config, error) {
	v := viper.New()
	v.SetConfigFile(path)

	if err := v.ReadInConfig(); err != nil {
		return nil, fmt.Errorf("read config: %w", err)
	}

	var cfg Config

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

	if server.Timeout <= 0 {
		return nil, fmt.Errorf("server timeout must be greater than zero")
	}

	return &cfg, nil
}
