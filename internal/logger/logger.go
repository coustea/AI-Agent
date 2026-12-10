// Package logger 统一管理网关日志，接管应用、Gin 和标准库日志的输出与文件轮转。
package logger

import (
	"fmt"
	"os"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
	"gopkg.in/natefinch/lumberjack.v2"
)

// NewBootstrap 创建配置加载前使用的引导日志器，将启动早期错误输出到标准错误流。
func NewBootstrap() *zap.Logger {
	// 正式配置尚未读取时先启用默认生产日志器，保证配置错误也有日志输出。
	return zap.Must(zap.NewProduction())
}

// Default 返回非空的日志器；调用方传入 nil 时回退为静默日志器，避免空指针异常。
func Default(log *zap.Logger) *zap.Logger {
	if log == nil {
		return zap.NewNop()
	}
	return log
}

// New 根据统一配置创建正式日志器，并接管 Gin 和标准库日志输出。
// 日志同时写入控制台和轮转文件，配置解析或日志适配失败时返回错误。
func New(cfg *config.Config) (*zap.Logger, error) {
	logCfg := cfg.Logger
	// 将配置中的级别名称转为 Zap 级别，非法名称直接返回启动错误。
	level, err := zapcore.ParseLevel(logCfg.Level)
	if err != nil {
		return nil, fmt.Errorf("parse logger level %q: %w", logCfg.Level, err)
	}

	// 按文件大小轮转，并依据备份数量、保留天数和压缩开关管理历史日志。
	writer := &lumberjack.Logger{
		Filename:   logCfg.Path,
		MaxSize:    logCfg.MaxSize,
		MaxBackups: logCfg.MaxBackups,
		MaxAge:     logCfg.MaxAge,
		Compress:   logCfg.Compress,
		LocalTime:  true,
	}

	// 统一时间、级别和调用位置的展示格式，方便人工阅读和定位源代码。
	encoderCfg := zap.NewProductionEncoderConfig()
	encoderCfg.EncodeTime = zapcore.ISO8601TimeEncoder
	encoderCfg.EncodeLevel = zapcore.CapitalLevelEncoder
	encoderCfg.EncodeCaller = zapcore.ShortCallerEncoder

	// 控制台和轮转文件共用编码器，便于按相同字段查日志。
	output := zapcore.NewMultiWriteSyncer(
		zapcore.Lock(os.Stdout),
		zapcore.AddSync(writer),
	)

	encoder := zapcore.NewConsoleEncoder(encoderCfg)
	// 在日志核心统一过滤级别，控制台和文件只接收通过过滤的同一份日志。
	core := zapcore.NewCore(encoder, output, level)
	log := zap.New(
		core,
		// 保留日志调用位置；panic 堆栈由 Recovery 显式记录。
		zap.AddCaller(),
	)

	// 将 Gin 的错误输出适配为 Error 级别，使框架错误与应用日志使用同一出口。
	errorLog, err := zap.NewStdLogAt(log, zap.ErrorLevel)
	if err != nil {
		return nil, fmt.Errorf("configure gin error log: %w", err)
	}
	// 标准库 HTTP 服务等组件使用 log 包输出的错误也汇入当前日志器。
	if _, err := zap.RedirectStdLogAt(log, zap.ErrorLevel); err != nil {
		return nil, fmt.Errorf("redirect server error log: %w", err)
	}

	// 接管 Gin 的普通输出和错误输出，业务组件则通过显式注入使用返回的日志器。
	gin.DefaultWriter = zap.NewStdLog(log).Writer()
	gin.DefaultErrorWriter = errorLog.Writer()
	return log, nil
}
