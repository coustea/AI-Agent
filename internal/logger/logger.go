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

func InitBootstrap() {
	zap.ReplaceGlobals(zap.Must(zap.NewProduction()))
}

func Init(logCfg config.LoggerConfig) error {
	level, err := zapcore.ParseLevel(logCfg.Level)
	if err != nil {
		return fmt.Errorf("parse logger level %q: %w", logCfg.Level, err)
	}

	writer := &lumberjack.Logger{
		Filename:   logCfg.Path,
		MaxSize:    logCfg.MaxSize,
		MaxBackups: logCfg.MaxBackups,
		MaxAge:     logCfg.MaxAge,
		Compress:   logCfg.Compress,
		LocalTime:  true,
	}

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
	core := zapcore.NewCore(encoder, output, level)
	logger := zap.New(
		core,
		zap.AddCaller(),
		zap.AddStacktrace(zapcore.ErrorLevel),
	)

	errorLog, err := zap.NewStdLogAt(logger, zap.ErrorLevel)
	if err != nil {
		return fmt.Errorf("configure gin error log: %w", err)
	}
	if _, err := zap.RedirectStdLogAt(logger, zap.ErrorLevel); err != nil {
		return fmt.Errorf("redirect server error log: %w", err)
	}

	zap.ReplaceGlobals(logger)
	gin.DefaultWriter = zap.NewStdLog(logger).Writer()
	gin.DefaultErrorWriter = errorLog.Writer()
	return nil
}
