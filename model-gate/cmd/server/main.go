// Package main is the only assembly entry point for ModelGate. run owns the
// complete startup/shutdown lifecycle; main only reports a final error.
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
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

const (
	serverReadHeaderTimeout = 10 * time.Second
	serverIdleTimeout       = 2 * time.Minute
	serverMaxHeaderBytes    = 1 << 20
	serverShutdownTimeout   = 60 * time.Second
	startupRecoveryTimeout  = 10 * time.Second
)

// main delegates all work to run so deferred resource cleanup always executes
// before the process exits. Bootstrap logging is the last-resort error channel.
func main() {
	if err := run(); err != nil {
		log := logger.NewBootstrap()
		log.Error("ModelGate stopped", zap.Error(err))
		_ = log.Sync()
		os.Exit(1)
	}
}

// run loads config, initializes infrastructure and model business services, then
// serves HTTP until SIGINT/SIGTERM. All resources created here are released by
// deferred cleanup when run returns, including on initialization failures.
func run() error {
	bootstrapLog := logger.NewBootstrap()
	defer func() { _ = bootstrapLog.Sync() }()

	cfg, err := config.Load("config.yaml")
	if err != nil {
		return fmt.Errorf("load config: %w", err)
	}
	appLog, err := logger.New(cfg)
	if err != nil {
		return fmt.Errorf("initialize logger: %w", err)
	}
	defer func() { _ = appLog.Sync() }()

	// Gin's standard error output shares the structured Zap logger.
	ginErrorLog, err := zap.NewStdLogAt(appLog, zap.ErrorLevel)
	if err != nil {
		return fmt.Errorf("configure gin error log: %w", err)
	}
	gin.DefaultWriter = zap.NewStdLog(appLog).Writer()
	gin.DefaultErrorWriter = ginErrorLog.Writer()

	// MySQL is migrated only for ModelGate's own api_keys and usage_records tables.
	sqlDB, err := database.NewMysql(cfg, appLog)
	if err != nil {
		return fmt.Errorf("initialize mysql: %w", err)
	}
	pool, err := sqlDB.DB()
	if err != nil {
		return fmt.Errorf("get mysql connection pool: %w", err)
	}
	defer func() { _ = pool.Close() }()
	if err := database.Migrate(sqlDB); err != nil {
		return fmt.Errorf("migrate database: %w", err)
	}

	rdb, err := database.NewRedisClient(cfg, appLog)
	if err != nil {
		return fmt.Errorf("initialize redis: %w", err)
	}
	defer func() { _ = rdb.Close() }()

	authService, err := service.NewAuthService(cfg.JWT.SecretKey)
	if err != nil {
		return fmt.Errorf("initialize auth service: %w", err)
	}
	keys, err := service.NewAPIKeyService(sqlDB, appLog)
	if err != nil {
		return fmt.Errorf("initialize api key service: %w", err)
	}

	providers, err := config.LoadProviders("provider.json")
	if err != nil {
		return fmt.Errorf("load providers: %w", err)
	}
	modelSpecs, err := config.LoadModels("models.json")
	if err != nil {
		return fmt.Errorf("load models: %w", err)
	}
	catalog, err := model.NewCatalog(modelSpecs, providers)
	if err != nil {
		return fmt.Errorf("initialize model catalog: %w", err)
	}
	proxies, err := proxy.NewHandlers(providers, appLog)
	if err != nil {
		return fmt.Errorf("initialize provider proxy: %w", err)
	}
	defer proxy.CloseIdleConnections(proxies)

	tokens, err := metering.NewTokenEstimator(cfg.Token.SafetyRatio)
	if err != nil {
		return fmt.Errorf("initialize token estimator: %w", err)
	}
	for name, spec := range modelSpecs {
		if err := tokens.ValidateModel(spec); err != nil {
			return fmt.Errorf("model %s: %w", name, err)
		}
	}
	usageRecorder := &metering.UsageRecorder{
		DB:           sqlDB,
		WriteTimeout: cfg.Usage.WriteTimeout(),
		Log:          appLog,
	}
	// Adopt legacy pending rows and recover already expired leases once before
	// accepting traffic, then keep a lightweight periodic recovery goroutine.
	startupCtx, cancelStartup := context.WithTimeout(context.Background(), startupRecoveryTimeout)
	recovered, err := usageRecorder.RecoverExpiredCalls(startupCtx)
	cancelStartup()
	if err != nil {
		return fmt.Errorf("recover expired usage calls: %w", err)
	}
	if recovered > 0 {
		appLog.Warn("recovered expired pending usage calls at startup", zap.Int64("count", recovered))
	}
	recoveryCtx, stopRecovery := context.WithCancel(context.Background())
	var recoveryWG sync.WaitGroup
	recoveryWG.Add(1)
	go func() {
		defer recoveryWG.Done()
		usageRecorder.RunRecovery(recoveryCtx)
	}()
	// Registered after DB/Redis defers so LIFO order stops it before closing dependencies.
	defer func() {
		stopRecovery()
		recoveryWG.Wait()
	}()

	gateway := model.NewGateway(catalog, tokens, usageRecorder, proxies, appLog)
	rateLimit := middleware.RateLimit(rdb, cfg.APIKey.UserRequestsPerMinute, time.Minute, appLog)
	engine := router.New(authService, keys, rateLimit, gateway, usageRecorder, appLog)

	address := net.JoinHostPort(cfg.Server.Host, strconv.Itoa(cfg.Server.Port))
	httpServer := newHTTPServer(address, engine)
	httpServer.ErrorLog = ginErrorLog
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", address, err)
	}
	appLog.Info("ModelGate listening", zap.String("address", listener.Addr().String()))

	serveErr := make(chan error, 1)
	go func() { serveErr <- httpServer.Serve(listener) }()

	signalCtx, stopSignals := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stopSignals()
	select {
	case err := <-serveErr:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return fmt.Errorf("http server stopped: %w", err)
	case <-signalCtx.Done():
	}

	appLog.Info("shutdown signal received, draining active requests")
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), serverShutdownTimeout)
	defer cancelShutdown()
	shutdownErr := httpServer.Shutdown(shutdownCtx)
	if shutdownErr != nil {
		appLog.Error("graceful shutdown timed out; forcing connections closed", zap.Error(shutdownErr))
		if closeErr := httpServer.Close(); closeErr != nil {
			appLog.Error("force close http server failed", zap.Error(closeErr))
		}
	}
	serveResult := <-serveErr
	if serveResult != nil && !errors.Is(serveResult, http.ErrServerClosed) {
		appLog.Error("http server exited with error", zap.Error(serveResult))
	}
	if shutdownErr != nil {
		return fmt.Errorf("graceful shutdown: %w", shutdownErr)
	}
	return nil
}

// newHTTPServer applies the transport hardening shared by the real service and
// its lifecycle tests. WriteTimeout is intentionally zero: streaming model
// responses may legitimately outlive any fixed write budget and are instead
// drained by Shutdown or canceled through the request context.
func newHTTPServer(address string, handler http.Handler) *http.Server {
	return &http.Server{
		Addr:              address,
		Handler:           handler,
		ReadHeaderTimeout: serverReadHeaderTimeout,
		IdleTimeout:       serverIdleTimeout,
		MaxHeaderBytes:    serverMaxHeaderBytes,
	}
}
