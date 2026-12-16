// logger_test.go 验证应用、Gin 和标准库日志统一输出，以及请求 Context 日志字段组合行为。

package logger_test

import (
	"context"
	"fmt"
	stdlog "log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	applogger "github.com/coustea/ModelGate/internal/logger"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// TestNewLogger 检查返回的日志器以及 Gin、标准库日志是否按级别正确写入同一文件。
func TestNewLogger(t *testing.T) {
	// 日志初始化会接管 Gin 和标准库输出，先保存原始状态，避免影响后续测试。
	ginOutput, ginErrors := gin.DefaultWriter, gin.DefaultErrorWriter
	stdOutput, stdFlags, stdPrefix := stdlog.Writer(), stdlog.Flags(), stdlog.Prefix()
	t.Cleanup(func() {
		gin.DefaultWriter, gin.DefaultErrorWriter = ginOutput, ginErrors
		stdlog.SetOutput(stdOutput)
		stdlog.SetFlags(stdFlags)
		stdlog.SetPrefix(stdPrefix)
	})

	// 使用测试独占的临时日志文件，避免读取或覆盖实际运行日志。
	path := filepath.Join(t.TempDir(), "app.log")
	cfg := config.Config{AppConfig: config.AppConfig{
		Logger: config.LoggerConfig{Level: "info", Path: path, MaxSize: 1},
	}}
	log, err := applogger.New(&cfg)
	if err != nil {
		t.Fatal(err)
	}

	// 从返回的日志器及接管的输出写入消息，同时写入一条应被 info 级别过滤掉的 debug 消息。
	log.Info("app info", zap.String("component", "test"))
	log.Sugar().Info("sugared info")
	log.Debug("filtered debug")
	_, _ = fmt.Fprintln(gin.DefaultWriter, "gin startup")
	_, _ = fmt.Fprintln(gin.DefaultErrorWriter, "gin failure")
	stdlog.Print("server failure")
	_ = log.Sync()

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	output := string(data)
	// 逐条检查级别和消息位于同一行，验证所有输出入口确实汇入同一日志文件。
	for _, entry := range []struct{ level, message string }{
		{"INFO", "app info"},
		{"INFO", "sugared info"},
		{"INFO", "gin startup"},
		{"ERROR", "gin failure"},
		{"ERROR", "server failure"},
	} {
		found := false
		for _, line := range strings.Split(output, "\n") {
			if strings.Contains(line, "\t"+entry.level+"\t") && strings.Contains(line, entry.message) {
				found = true
				break
			}
		}
		if !found {
			t.Errorf("missing %s log %q in file", entry.level, entry.message)
		}
	}
	// 除消息存在之外，还要确认结构化字段保留且低级别日志没有落盘。
	if !strings.Contains(output, `"component": "test"`) || strings.Contains(output, "filtered debug") {
		t.Errorf("structured fields or configured log level not applied: %s", output)
	}
}

// TestRequestIDField 验证 applogger.RequestIDField 在有/无请求 ID 及 nil Context 下的日志字段行为。
func TestRequestIDField(t *testing.T) {
	if applogger.Default(nil) == nil {
		t.Fatal("applogger.Default(nil) must return a non-nil logger")
	}

	core, logs := observer.New(zap.DebugLevel)
	log := zap.New(core).With(zap.String("provider", "demo"))

	ctx := applogger.WithRequestID(context.Background(), "req-123")
	log.Info("with request id", applogger.RequestIDField(ctx))
	log.Info("without request id", applogger.RequestIDField(context.Background()))
	log.Info("nil context", applogger.RequestIDField(nil))

	entries := logs.All()
	if len(entries) != 3 {
		t.Fatalf("expected 3 log entries, got %d", len(entries))
	}
	if entries[0].ContextMap()["provider"] != "demo" || entries[0].ContextMap()["request_id"] != "req-123" {
		t.Fatalf("unexpected fields with request ID: %v", entries[0].ContextMap())
	}
	for i := 1; i <= 2; i++ {
		if entries[i].ContextMap()["provider"] != "demo" {
			t.Fatalf("missing provider field in entry %d: %v", i, entries[i].ContextMap())
		}
		if _, exists := entries[i].ContextMap()["request_id"]; exists {
			t.Fatalf("unexpected request_id field in entry %d: %v", i, entries[i].ContextMap())
		}
	}
}
