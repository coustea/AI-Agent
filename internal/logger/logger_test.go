// logger_test.go 验证应用、Gin 和标准库日志统一输出，以及日志级别过滤和结构化字段保留。

package logger

import (
	"fmt"
	stdlog "log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// TestInitGlobalLogging 检查各日志入口的消息与级别是否正确写入同一文件。
func TestInitGlobalLogging(t *testing.T) {
	// 日志初始化会修改全局状态，先保存所有输出配置，避免影响后续测试。
	previous := zap.L()
	ginOutput, ginErrors := gin.DefaultWriter, gin.DefaultErrorWriter
	stdOutput, stdFlags, stdPrefix := stdlog.Writer(), stdlog.Flags(), stdlog.Prefix()
	// 无论测试成功还是中途失败，都恢复 Zap、Gin 和标准库日志的原始状态。
	t.Cleanup(func() {
		zap.ReplaceGlobals(previous)
		gin.DefaultWriter, gin.DefaultErrorWriter = ginOutput, ginErrors
		stdlog.SetOutput(stdOutput)
		stdlog.SetFlags(stdFlags)
		stdlog.SetPrefix(stdPrefix)
	})

	// 使用测试独占的临时日志文件，避免读取或覆盖实际运行日志。
	path := filepath.Join(t.TempDir(), "app.log")
	cfg := config.Config{App: config.AppConfig{
		Logger: config.LoggerConfig{Level: "info", Path: path, MaxSize: 1},
	}}
	if err := Init(&cfg); err != nil {
		t.Fatal(err)
	}

	// 从不同日志入口写入消息，同时写入一条应被 info 级别过滤掉的 debug 消息。
	zap.L().Info("global info", zap.String("component", "test"))
	zap.S().Info("sugared info")
	zap.L().Debug("filtered debug")
	_, _ = fmt.Fprintln(gin.DefaultWriter, "gin startup")
	_, _ = fmt.Fprintln(gin.DefaultErrorWriter, "gin failure")
	stdlog.Print("server failure")
	_ = zap.L().Sync()

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	output := string(data)
	// 逐条检查级别和消息位于同一行，验证所有输出入口确实汇入同一日志文件。
	for _, entry := range []struct{ level, message string }{
		{"INFO", "global info"},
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
