package main

import (
	"net"
	"strconv"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/relay"
	"github.com/coustea/ModelGate/internal/router"
	"go.uber.org/zap"
)

func main() {
	// 配置加载失败时也通过 Zap 记录到 stderr。
	logger.InitBootstrap()
	defer func() { _ = zap.L().Sync() }()

	cfg, err := config.Load("config.yaml")
	if err != nil {
		zap.L().Fatal("load config failed", zap.Error(err))
	}

	if err := logger.Init(cfg.App.Logger); err != nil {
		zap.L().Fatal("initialize logger failed", zap.Error(err))
	}

	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		zap.L().Fatal("load providers failed", zap.Error(err))
	}

	relayService, err := relay.New(providers)
	if err != nil {
		zap.L().Fatal("initialize relay failed", zap.Error(err))
	}

	engine := router.New(relayService)

	server := cfg.App.Server
	address := net.JoinHostPort(server.Host, strconv.Itoa(server.Port))

	zap.L().Info("ModelGate listening", zap.String("address", address))

	if err := engine.Run(address); err != nil {
		zap.L().Fatal("gin server stopped", zap.Error(err))
	}
}
