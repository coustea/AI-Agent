// logger_test.go 验证 internal/logger 的统一日志输出与请求 Context 字段契约：New 将应用和标准库日志
// 按配置级别统一输出并落盘到同一文件，RequestIDField 在有/无请求 ID 及 nil Context 下正确附加或省略字段。

package logger_test

import (
	"context"
	stdlog "log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	applogger "github.com/coustea/ModelGate/internal/logger"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// TestNewLogger 检查返回的日志器以及标准库日志是否按级别正确写入同一文件。
func TestNewLogger(t *testing.T) {
	// 日志初始化会接管标准库输出，先保存原始状态，避免影响后续测试。
	stdOutput, stdFlags, stdPrefix := stdlog.Writer(), stdlog.Flags(), stdlog.Prefix()
	t.Cleanup(func() {
		// 无论用例在何处 Fatal 退出都恢复标准库全局状态，避免污染其他测试或测试框架输出。
		stdlog.SetOutput(stdOutput)
		stdlog.SetFlags(stdFlags)
		stdlog.SetPrefix(stdPrefix)
	})

	// 使用测试独占的临时日志文件，避免读取或覆盖实际运行日志。
	path := filepath.Join(t.TempDir(), "app.log")
	// 只提供 New 依赖的 level、path 与轮转大小；info 级别同时覆盖 info 放行和 debug 过滤。
	cfg := config.Config{AppConfig: config.AppConfig{
		Logger: config.LoggerConfig{Level: "info", Path: path, MaxSize: 1},
	}}
	log, err := applogger.New(&cfg)
	// New 会构建核心并接管标准库 ERROR 输出；初始化失败意味着实际进程无法启动。
	if err != nil {
		t.Fatal(err)
	}

	// 从返回的日志器及接管的输出写入消息，同时写入一条应被 info 级别过滤掉的 debug 消息。
	// 强类型入口携带结构化字段，后续断言字段编码未丢失。
	log.Info("app info", zap.String("component", "test"))
	// Sugar 入口验证与强类型入口共用同一核心和输出目标。
	log.Sugar().Info("sugared info")
	// 低于配置级别的 debug 日志必须被过滤，不能落盘。
	log.Debug("filtered debug")
	// 标准库 Print 在 RedirectStdLogAt 后映射为 ERROR 级别并汇入同一日志文件。
	stdlog.Print("server failure")
	// 先刷盘再读文件，避免缓冲导致断言看到旧内容；忽略同步错误，本用例只验证落盘内容。
	_ = log.Sync()

	// 从配置路径读取实际落盘内容，若 New 未创建文件或写错目标则直接失败。
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	output := string(data)
	// 逐条检查级别和消息位于同一行，验证所有输出入口确实汇入同一日志文件。
	for _, entry := range []struct{ level, message string }{
		{"INFO", "app info"},
		{"INFO", "sugared info"},
		{"ERROR", "server failure"},
	} {
		found := false
		for _, line := range strings.Split(output, "\n") {
			// 按制表符分隔列匹配级别，避免时间或调用路径中的子串误命中；同时要求该行包含消息。
			if strings.Contains(line, "\t"+entry.level+"\t") && strings.Contains(line, entry.message) {
				found = true
				break
			}
		}
		// 使用 Errorf 汇总所有缺失条目，一次运行即可暴露全部输出入口问题。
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
	// Default(nil) 供未配置日志器的调用方安全降级；返回 nil 会导致运行期空指针。
	if applogger.Default(nil) == nil {
		t.Fatal("applogger.Default(nil) must return a non-nil logger")
	}

	// 使用内存 observer 捕获结构化字段而无需写盘；
	// 预置 provider 字段，用于验证 RequestIDField 只追加自身字段而不覆盖调用方已有上下文。
	core, logs := observer.New(zap.DebugLevel)
	log := zap.New(core).With(zap.String("provider", "demo"))

	// 通过 WithRequestID 把请求 ID 绑定到 Context，随后验证三种输入都被安全处理。
	ctx := applogger.WithRequestID(context.Background(), "req-123")
	// 有 ID 时应生成 request_id 字段，并与预置 provider 字段共存。
	log.Info("with request id", applogger.RequestIDField(ctx))
	// 无 ID 时应返回 zap.Skip()，不得向日志追加空的 request_id 字段。
	log.Info("without request id", applogger.RequestIDField(context.Background()))
	// nil Context 属于合法边界输入，必须安全跳过字段而不能触发空指针 panic。
	log.Info("nil context", applogger.RequestIDField(nil))

	entries := logs.All()
	// 三个场景必须各产生一条日志，确保后续按索引断言不错位，也确认 observer 未丢弃 Info 记录。
	if len(entries) != 3 {
		t.Fatalf("expected 3 log entries, got %d", len(entries))
	}
	// 第一条应同时保留预置 provider 与解析出的 request_id，验证字段组合正确。
	if entries[0].ContextMap()["provider"] != "demo" || entries[0].ContextMap()["request_id"] != "req-123" {
		t.Fatalf("unexpected fields with request ID: %v", entries[0].ContextMap())
	}
	for i := 1; i <= 2; i++ {
		// 无请求 ID 与 nil Context 都必须保留调用方已有字段，证明请求字段处理不影响原字段。
		if entries[i].ContextMap()["provider"] != "demo" {
			t.Fatalf("missing provider field in entry %d: %v", i, entries[i].ContextMap())
		}
		// 关键契约是字段完全不存在而非空字符串；若出现该键说明 zap.Skip 失效，日志会附带无效字段。
		if _, exists := entries[i].ContextMap()["request_id"]; exists {
			t.Fatalf("unexpected request_id field in entry %d: %v", i, entries[i].ContextMap())
		}
	}
}
