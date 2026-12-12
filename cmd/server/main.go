// Package main 是 ModelGate 服务的启动入口，负责加载配置、初始化依赖并启动 HTTP 服务。
package main

import (
	"net"
	"strconv"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/handler"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// main 按日志引导、配置加载、依赖初始化、路由注册的顺序启动网关。
// 任一步骤失败都记录错误并终止启动，避免以不完整的状态提供服务。
func main() {
	// 配置加载失败时也通过引导 Zap 日志器记录到 stderr。
	log := logger.NewBootstrap()
	// 退出清理时捕获 log 变量，确保切换到正式日志器后刷新的是正式日志器。
	defer func() { _ = log.Sync() }()

	// 先完成配置解码和校验，再将同一个配置指针传给需要配置的初始化函数。
	cfg, err := config.Load("config.yaml")
	if err != nil {
		log.Fatal("load config failed", zap.Error(err))
	}

	// 正式日志初始化后，后续依赖通过组合显式接收该日志器实例。
	appLog, err := logger.New(cfg)
	if err != nil {
		log.Fatal("initialize logger failed", zap.Error(err))
	}
	_ = log.Sync()
	log = appLog

	// Redis 必须通过连通性检查才继续启动，避免服务接收请求后才发现依赖不可用。
	rdb, err := database.NewRedisClient(cfg, log)
	if err != nil {
		log.Fatal("initialize redis failed", zap.Error(err))
	}
	// main 正常返回时关闭连接池；Fatal 会直接退出进程，不执行 defer。
	defer func() { _ = rdb.Close() }()

	apiKeyService, err := service.NewAPIKeyService(rdb, log)
	if err != nil {
		log.Fatal("initialize api key service failed", zap.Error(err))
	}

	// 供应商地址和密钥独立加载，在启动阶段构建后续请求共用的代理表。
	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		log.Fatal("load providers failed", zap.Error(err))
	}

	// 逐个校验供应商 URL，任一代理构建失败都终止启动，防止带着错误配置运行。
	relayService, err := service.NewRelayService(providers, log)
	if err != nil {
		log.Fatal("initialize relay failed", zap.Error(err))
	}

	engine := gin.New()
	// 禁用代理信任，客户端 IP 以连接的对端地址为准。
	_ = engine.SetTrustedProxies(nil)

	// 路由统一装配全局中间件与认证分组，共享同一个 API Key 服务。
	mw := middleware.New(cfg, log, apiKeyService)
	router.Register(engine, router.Handlers{
		RelayHandler:  handler.NewRelayHandler(relayService, log),
		APIKeyHandler: handler.NewAPIKeyHandler(cfg.APIKey.Secret, apiKeyService, log),
		Middleware:    mw,
	})

	server := cfg.Server
	// 使用标准库组合监听地址，兼容需要方括号包围的 IPv6 主机地址。
	address := net.JoinHostPort(server.Host, strconv.Itoa(server.Port))

	log.Info("ModelGate listening", zap.String("address", address))

	// Run 阻塞处理 HTTP 请求，监听失败等返回错误统一交给启动日志记录。
	if err := engine.Run(address); err != nil {
		log.Fatal("gin server stopped", zap.Error(err))
	}
}
