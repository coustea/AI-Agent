// Package main 是 ModelGate 服务的启动入口，负责加载配置、初始化依赖并启动 HTTP 服务。
package main

import (
	"net"
	"strconv"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/relay"
	"github.com/coustea/ModelGate/internal/router"
	"go.uber.org/zap"
)

// main 按日志引导、配置加载、依赖初始化、路由注册的顺序启动网关。
// 任一步骤失败都记录错误并终止启动，避免以不完整的状态提供服务。
func main() {
	// 配置加载失败时也通过 Zap 记录到 stderr。
	logger.InitBootstrap()
	// 在退出清理时获取当前的全局日志器，确保配置加载后替换的日志器也会被刷新。
	defer func() { _ = zap.L().Sync() }()

	// 先完成配置解码和校验，再将同一个配置指针传给需要配置的初始化函数。
	cfg, err := config.Load("config.yaml")
	if err != nil {
		zap.L().Fatal("load config failed", zap.Error(err))
	}

	// 正式日志初始化后，后续依赖的启动错误会同时输出到控制台和轮转文件。
	if err := logger.Init(cfg); err != nil {
		zap.L().Fatal("initialize logger failed", zap.Error(err))
	}

	// Redis 必须通过连通性检查才继续启动，避免服务接收请求后才发现依赖不可用。
	rdb, err := database.NewRedisClient(cfg)
	if err != nil {
		zap.L().Fatal("initialize redis failed", zap.Error(err))
	}
	// main 正常返回时关闭连接池；Fatal 会直接退出进程，不执行 defer。
	defer func() { _ = rdb.Close() }()

	// 供应商地址和密钥独立加载，在启动阶段构建后续请求共用的代理表。
	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		zap.L().Fatal("load providers failed", zap.Error(err))
	}

	// 逐个校验供应商 URL，任一代理构建失败都终止启动，防止带着错误配置运行。
	relayService, err := relay.New(providers)
	if err != nil {
		zap.L().Fatal("initialize relay failed", zap.Error(err))
	}

	engine := router.New(relayService)

	server := cfg.App.Server
	// 使用标准库组合监听地址，兼容需要方括号包围的 IPv6 主机地址。
	address := net.JoinHostPort(server.Host, strconv.Itoa(server.Port))

	zap.L().Info("ModelGate listening", zap.String("address", address))

	// Run 阻塞处理 HTTP 请求，监听失败等返回错误统一交给启动日志记录。
	if err := engine.Run(address); err != nil {
		zap.L().Fatal("gin server stopped", zap.Error(err))
	}
}
