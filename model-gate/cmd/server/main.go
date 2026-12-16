// Package main 是 ModelGate 服务的启动入口，负责加载配置、初始化依赖并启动 HTTP 服务。
package main

import (
	"net"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/coustea/ModelGate/internal/token"
	"go.uber.org/zap"
)

// main 按日志引导、配置加载、依赖初始化、路由注册的顺序启动网关。
// 任一步骤失败都记录错误并终止启动，避免以不完整的状态提供服务。
func main() {
	// 配置加载失败时也通过引导 Zap 日志器记录到 stderr。
	log := logger.NewBootstrap()
	// 退出清理时捕获 log 变量，确保切换到正式日志器后刷新的是正式日志器。
	defer func() { _ = log.Sync() }()

	cfg, err := config.Load("config.yaml")
	if err != nil {
		log.Fatal("load config failed", zap.Error(err))
	}

	appLog, err := logger.New(cfg)
	if err != nil {
		log.Fatal("initialize logger failed", zap.Error(err))
	}
	_ = log.Sync()
	log = appLog

	sql, err := database.NewMysql(cfg, log)
	if err != nil {
		log.Fatal("initialize mysql failed", zap.Error(err))
	}
	sqlDB, err := sql.DB()
	if err != nil {
		log.Fatal("get mysql connection pool failed", zap.Error(err))
	}
	defer func() { _ = sqlDB.Close() }()

	// 只迁移网关自有的 api_keys 表，users 表由 Mentorly 维护。
	if err := database.Migrate(sql); err != nil {
		log.Fatal("migrate database failed", zap.Error(err))
	}

	rdb, err := database.NewRedisClient(cfg, log)
	if err != nil {
		log.Fatal("initialize redis failed", zap.Error(err))
	}
	defer func() { _ = rdb.Close() }()

	authService, err := service.NewAuthService(sql, cfg.JWT.SecretKey)
	if err != nil {
		log.Fatal("initialize auth service failed", zap.Error(err))
	}
	keys, err := service.NewAPIKeyService(sql, log)
	if err != nil {
		log.Fatal("initialize api key service failed", zap.Error(err))
	}

	// 供应商地址和密钥独立加载，在启动阶段构建后续请求共用的代理表。
	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		log.Fatal("load providers failed", zap.Error(err))
	}
	modelSpecs, err := config.LoadModels("models.json")
	if err != nil {
		log.Fatal("load models failed", zap.Error(err))
	}
	if err := config.ValidateModelProviders(modelSpecs, providers); err != nil {
		log.Fatal("validate models failed", zap.Error(err))
	}

	proxies, err := proxy.NewHandlers(providers, log)
	if err != nil {
		log.Fatal("initialize relay failed", zap.Error(err))
	}

	tokenService := token.NewService(modelSpecs)
	usageRecorder, err := service.NewUsageRecorder(sql, log)
	if err != nil {
		log.Fatal("initialize usage recorder failed", zap.Error(err))
	}
	defer usageRecorder.Close()

	rateLimit := middleware.RateLimit(rdb, cfg.APIKey.UserRequestsPerMinute, time.Minute, log)
	engine := router.New(authService, keys, rateLimit, proxies, tokenService, usageRecorder, log)

	server := cfg.Server
	address := net.JoinHostPort(server.Host, strconv.Itoa(server.Port))

	log.Info("ModelGate listening", zap.String("address", address))

	if err := engine.Run(address); err != nil {
		log.Fatal("gin server stopped", zap.Error(err))
	}
}
