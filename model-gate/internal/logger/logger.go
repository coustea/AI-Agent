// Package logger 统一管理网关日志，接管应用和标准库日志的输出与文件轮转。
// 日志器只负责输出通道、级别过滤与轮转；业务字段由调用方通过 Zap Field 传入。
package logger

import (
	"fmt"
	"os"

	"github.com/coustea/ModelGate/internal/config"
	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
	"gopkg.in/natefinch/lumberjack.v2"
)

// NewBootstrap 创建引导日志器，将最终错误输出到标准错误流。
// 用于 run 返回任意错误时的最终错误输出，涵盖配置加载后的初始化与关闭失败；不写轮转文件。
func NewBootstrap() *zap.Logger {
	// 正式配置尚未读取时先启用默认生产日志器，保证配置错误也有日志输出。
	return zap.Must(zap.NewProduction())
}

// Default 返回非空的日志器；调用方传入 nil 时回退为静默日志器，避免空指针异常。
func Default(log *zap.Logger) *zap.Logger {
	if log == nil {
		// nil 日志器调用日志方法会触发空指针 panic；静默回退让测试与可选依赖可安全传 nil。
		return zap.NewNop()
	}
	return log
}

// New 根据统一配置创建正式日志器，并接管标准库日志输出。
// 日志同时写入控制台和轮转文件，配置解析或日志适配失败时返回错误。
// cfg.App.Log.Level 必须是合法的 Zap 级别名称，Path 指定轮转日志文件。
// 返回前会把标准库默认 log 包的输出以 Error 级别重定向到该日志器（进程级副作用）；
// 调用方负责在退出前调用 Sync 刷新缓冲。
func New(cfg *config.Config) (*zap.Logger, error) {
	logCfg := cfg.App.Log
	// 将配置中的级别名称转为 Zap 级别，非法名称直接返回启动错误。
	level, err := zapcore.ParseLevel(logCfg.Level)
	if err != nil {
		return nil, fmt.Errorf("parse logger level %q: %w", logCfg.Level, err)
	}

	// 按文件大小轮转，并依据备份数量、保留天数和压缩开关管理历史日志。
	// LocalTime 让轮转备份文件名中的时间戳按本地时区生成。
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
	// 使用 Lock 串行化标准输出写入，并用 AddSync 让 lumberjack 满足 WriteSyncer 接口。
	output := zapcore.NewMultiWriteSyncer(
		zapcore.Lock(os.Stdout),
		zapcore.AddSync(writer),
	)

	// 编码器只负责格式化字段，不做级别过滤；过滤由下方 Core 统一决定。
	encoder := zapcore.NewConsoleEncoder(encoderCfg)
	// 在日志核心统一过滤级别，控制台和文件只接收通过过滤的同一份日志。
	core := zapcore.NewCore(encoder, output, level)
	log := zap.New(
		core,
		// 保留日志调用位置；panic 堆栈由请求生命周期中间件显式记录。
		zap.AddCaller(),
	)

	// 标准库 HTTP 服务等组件使用 log 包输出的错误也汇入当前日志器。
	if _, err := zap.RedirectStdLogAt(log, zap.ErrorLevel); err != nil {
		// 重定向失败说明日志出口未完全统一，按启动错误返回而不是继续运行。
		return nil, fmt.Errorf("redirect server error log: %w", err)
	}
	// 此时日志器可并发使用；缓冲刷新由调用方在进程退出前通过 Sync 完成。
	return log, nil
}
