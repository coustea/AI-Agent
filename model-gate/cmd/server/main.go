// Package main 是 ModelGate 唯一的装配入口。run 负责完整的启动与关闭生命周期，
// main 只负责输出最终错误。
package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/llm"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"github.com/coustea/ModelGate/internal/repository/redis"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// 传输层限制与关闭超时的统一基线，由生产入口和生命周期测试共用，
// 避免两处使用不同的服务端约束。
const (
	serverReadHeaderTimeout = 10 * time.Second
	serverIdleTimeout       = 2 * time.Minute
	serverMaxHeaderBytes    = 1 << 20
	serverShutdownTimeout   = 60 * time.Second
)

// main 把所有工作委托给 run，保证进程退出前总会执行 defer 清理；
// 启动日志是最后的错误输出通道。run 返回非 nil 时以退出码 1 结束进程。
func main() {
	if err := run(); err != nil {
		// 此时正式日志器可能尚未创建，只能用引导日志器输出最终启动或运行错误。
		log := logger.NewBootstrap()
		log.Error("ModelGate stopped", zap.Error(err))
		// 退出前刷新日志缓冲，防止错误记录在进程终止时丢失。
		_ = log.Sync()
		// 在 main 中退出而不是在 run 中退出，确保 run 里的 defer 清理已经执行完毕。
		os.Exit(1)
	}
}

// run 加载配置，初始化基础设施与模型业务服务，然后提供 HTTP 服务直到收到 SIGINT/SIGTERM。
// 这里创建的所有资源都在 run 返回时通过 defer 释放，
// 初始化失败时也一样。任何启动失败或优雅关闭超时都会返回带上下文包装的错误；
// 成功返回 nil 表示 HTTP 服务已完成排空并关闭。
func run() error {
	// 配置固定从进程工作目录的 config.yaml 读取，模型目录与模型参数配置由独立 model.json 提供。
	cfg, err := config.Load("config.yaml")
	if err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	// 模型目录与模型参数配置严格校验后再进入外部资源初始化，配置错误不会先触达数据库或上游。
	registry, err := config.LoadModels("model.json")
	if err != nil {
		return fmt.Errorf("load models: %w", err)
	}
	// 日志器创建成功后立即注册 Sync，保证后续每条返回路径都会刷新输出缓冲。
	appLog, err := logger.New(cfg)
	if err != nil {
		return fmt.Errorf("initialize logger: %w", err)
	}
	defer func() { _ = appLog.Sync() }()

	// Gin 的标准错误输出复用结构化 Zap 日志。
	ginErrorLog, err := zap.NewStdLogAt(appLog, zap.ErrorLevel)
	if err != nil {
		return fmt.Errorf("configure gin error log: %w", err)
	}
	// 将 Gin 的常规日志也重定向到同一个 Zap 日志器，避免出现独立的输出通道。
	gin.DefaultWriter = zap.NewStdLog(appLog).Writer()
	gin.DefaultErrorWriter = ginErrorLog.Writer()

	// 模型目录与供应商连接属于纯配置装配；先完成校验，配置错误时不连接或迁移数据库。
	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		return fmt.Errorf("load providers: %w", err)
	}
	// 目录只由 model.json 中显式登记的模型构建，不从上游模型列表自动扩展。
	// 模型清单加载阶段已校验 ID 唯一、参数完整且预算有效，这里绑定为只读目录并校验 Provider 引用。
	routes := make(map[string]config.ModelSpec, len(registry.Models))
	for _, model := range registry.Models {
		routes[model.ID] = model
	}
	// 构建只读模型目录并校验模型到 Provider 与上游模型的引用关系，失败则中止启动。
	modelCatalog, err := llm.NewCatalog(routes, providers)
	if err != nil {
		return fmt.Errorf("initialize model catalog: %w", err)
	}
	// 按 Provider 预构建反向代理处理器；关闭回调释放共享 HTTP 传输的空闲连接。
	proxies, closeProxies, err := proxy.NewHandlers(providers, appLog)
	if err != nil {
		return fmt.Errorf("initialize provider proxy: %w", err)
	}
	defer closeProxies()

	// 建立数据库访问层并获取底层连接池，连接错误在服务监听前立即暴露。
	// MySQL 迁移只涉及 ModelGate 自有的 api_keys 与 usage_records 表。
	sqlDB, err := mysql.NewMysql(cfg, appLog)
	if err != nil {
		return fmt.Errorf("initialize mysql: %w", err)
	}
	// sqlDB 基于 GORM，需要显式关闭底层连接池，确保退出或后续初始化失败时释放连接。
	pool, err := sqlDB.DB()
	if err != nil {
		return fmt.Errorf("get mysql connection pool: %w", err)
	}
	defer func() { _ = pool.Close() }()
	// 仓储只负责 api_keys 表持久化，默认 Key 的加解密由业务服务负责。
	apiKeyRepository := mysql.NewAPIKeyRepository(sqlDB)
	// 加密密钥在迁移前校验，避免缺失或过短的配置先对数据库产生副作用。
	keys, err := service.NewAPIKeyService(apiKeyRepository, os.Getenv("MODELGATE_KEY_ENCRYPTION_KEY"), appLog)
	if err != nil {
		return fmt.Errorf("initialize api key service: %w", err)
	}
	// 密钥服务初始化成功后才执行迁移，确保配置错误不会先改动表结构。
	if err := mysql.Migrate(sqlDB); err != nil {
		return fmt.Errorf("migrate database: %w", err)
	}

	// Redis 提供限流计数与每用户当前模型选择，初始化时立即校验连通性。
	rdb, err := redis.NewRedisClient(cfg, appLog)
	if err != nil {
		return fmt.Errorf("initialize redis: %w", err)
	}
	// 退出时关闭 Redis 客户端并释放连接池。
	defer func() { _ = rdb.Close() }()

	// JWT 验签通过后由 ActiveUser 查询 users 表确认账号存在且启用。
	authService := service.NewAuthService(cfg.JWT.SecretKey, mysql.ActiveUser(sqlDB))
	// Usage 仓储既用于写入计量记录，也用于提供管理端查询。
	usageRepository := mysql.NewUsageRepository(sqlDB)

	// 安全比例从上下文窗口中预留一段估算余量，避免输入预算贴近模型实际上限。
	safetyRatio := cfg.Token.SafetyRatio
	// 计量记录器校验仓储依赖，写库超时取自 Usage 配置并独立于请求取消信号。
	usageRecorder, err := metering.NewUsageRecorder(usageRepository, cfg.Usage.WriteTimeout(), appLog)
	if err != nil {
		return fmt.Errorf("initialize usage recorder: %w", err)
	}
	// 启动前先回收一次已过期的 pending 租约；写出超时由 UsageRecorder 的 WriteTimeout
	// 约束，调用上下文不附加无效的截止时间。
	recovered, err := usageRecorder.RecoverExpiredCalls(context.Background())
	if err != nil {
		return fmt.Errorf("recover expired usage calls: %w", err)
	}
	if recovered > 0 {
		appLog.Warn("recovered expired pending usage calls at startup", zap.Int64("count", recovered))
	}
	// 后台回收使用独立 Context 和 WaitGroup：关闭时先取消再等待协程退出，
	// 防止依赖已经关闭后仍有回收任务写库。
	recoveryCtx, stopRecovery := context.WithCancel(context.Background())
	var recoveryWG sync.WaitGroup
	recoveryWG.Add(1)
	go func() {
		defer recoveryWG.Done()
		usageRecorder.RunRecovery(recoveryCtx)
	}()
	// 在 DB/Redis 的 defer 之后注册，按后进先出顺序在关闭依赖前停止回收协程。
	defer func() {
		stopRecovery()
		recoveryWG.Wait()
	}()
	// 模型选择仓储把每个用户的当前模型保存在 Redis，未选择时由服务层回退默认模型。
	selection, err := redis.NewModelSelectionRepository(rdb)
	if err != nil {
		return fmt.Errorf("initialize model selection: %w", err)
	}
	// Usage 查询服务只读取持久化记录；模型服务组合目录、计量、代理与选择仓储，
	// 并使用 model.json 第一项模型作为未选择时的默认模型（LoadModels 已保证列表非空）。
	usageService := service.NewUsageService(usageRepository)
	// 启动时按目录与安全比例预计算各模型输入预算，配置无法容纳输入时在监听前失败。
	modelService, err := service.NewModelService(modelCatalog, usageRecorder, proxies, selection, registry.Models[0].ID, safetyRatio, appLog)
	if err != nil {
		return fmt.Errorf("initialize model service: %w", err)
	}
	// 限流按用户维度计数，在固定一分钟窗口内限制每用户请求数。
	rateLimitStore, err := redis.NewRateLimitRepository(rdb, cfg.APIKey.UserRequestsPerMinute, time.Minute)
	if err != nil {
		return fmt.Errorf("initialize rate limiter: %w", err)
	}
	// 路由层只负责组装 Gin 引擎、中间件与端点，所有依赖在这里完成构造和注入。
	engine := router.New(authService, keys, usageService, modelService, rateLimitStore, appLog)

	// 使用 JoinHostPort 拼接监听地址，同时兼容 IPv6 字面量主机。
	address := net.JoinHostPort(cfg.Server.Host, strconv.Itoa(cfg.Server.Port))
	httpServer := newHTTPServer(address, engine)
	// 将 Gin 运行期错误接入结构化日志器，避免进入脱离级别控制的标准库输出。
	httpServer.ErrorLog = ginErrorLog
	// 先同步绑定监听端口再启动 Serve，端口占用等错误会在启动阶段直接返回。
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", address, err)
	}
	appLog.Info("ModelGate listening", zap.String("address", listener.Addr().String()))

	// Serve 在独立协程中阻塞运行；缓冲错误通道保证协程发送结果时不会阻塞。
	serveErr := make(chan error, 1)
	go func() { serveErr <- httpServer.Serve(listener) }()

	// 同时监听中断信号与 Serve 退出，由先到达的事件决定正常关闭或异常返回。
	signalCtx, stopSignals := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stopSignals()
	select {
	case err := <-serveErr:
		// Serve 在关闭流程之外先行返回时，http.ErrServerClosed 视为正常结束，其他错误向上返回。
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return fmt.Errorf("http server stopped: %w", err)
	case <-signalCtx.Done():
	}

	appLog.Info("shutdown signal received, draining active requests")
	// 优雅关闭为活跃请求（包括流式响应）预留固定排空时间，超时后强制关闭连接。
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), serverShutdownTimeout)
	defer cancelShutdown()
	shutdownErr := httpServer.Shutdown(shutdownCtx)
	if shutdownErr != nil {
		appLog.Error("graceful shutdown timed out; forcing connections closed", zap.Error(shutdownErr))
		// Shutdown 超时不会断开活跃连接，需显式 Close 强制关闭这些连接。
		if closeErr := httpServer.Close(); closeErr != nil {
			appLog.Error("force close http server failed", zap.Error(closeErr))
		}
	}
	// 等待 Serve 协程退出并取回结果；Shutdown 或 Close 后的 ErrServerClosed 属于正常收尾。
	serveResult := <-serveErr
	if serveResult != nil && !errors.Is(serveResult, http.ErrServerClosed) {
		appLog.Error("http server exited with error", zap.Error(serveResult))
	}
	// 排空超时才是关闭阶段的主错误，即使强制 Close 成功也不掩盖该语义。
	if shutdownErr != nil {
		return fmt.Errorf("graceful shutdown: %w", shutdownErr)
	}
	return nil
}

// newHTTPServer 应用真实服务与生命周期测试共用的传输层加固配置。
// WriteTimeout 刻意为 0：流式模型响应可能合理超过任何固定写超时，
// 因此改由 Shutdown 排空，或通过请求上下文取消。该函数只构造服务配置，
// 不绑定端口，Listener、Serve 与 Shutdown 的生命周期由调用方管理。
func newHTTPServer(address string, handler http.Handler) *http.Server {
	// 这里只装配非零限制与零值 WriteTimeout，不执行任何网络或启动副作用。
	return &http.Server{
		Addr:              address,
		Handler:           handler,
		ReadHeaderTimeout: serverReadHeaderTimeout,
		IdleTimeout:       serverIdleTimeout,
		MaxHeaderBytes:    serverMaxHeaderBytes,
	}
}
