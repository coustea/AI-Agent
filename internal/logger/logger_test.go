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

func TestInitGlobalLogging(t *testing.T) {
	previous := zap.L()
	ginOutput, ginErrors := gin.DefaultWriter, gin.DefaultErrorWriter
	stdOutput, stdFlags, stdPrefix := stdlog.Writer(), stdlog.Flags(), stdlog.Prefix()
	t.Cleanup(func() {
		zap.ReplaceGlobals(previous)
		gin.DefaultWriter, gin.DefaultErrorWriter = ginOutput, ginErrors
		stdlog.SetOutput(stdOutput)
		stdlog.SetFlags(stdFlags)
		stdlog.SetPrefix(stdPrefix)
	})

	path := filepath.Join(t.TempDir(), "app.log")
	cfg := config.LoggerConfig{Level: "info", Path: path, MaxSize: 1}
	if err := Init(cfg); err != nil {
		t.Fatal(err)
	}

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
	if !strings.Contains(output, `"component": "test"`) || strings.Contains(output, "filtered debug") {
		t.Errorf("structured fields or configured log level not applied: %s", output)
	}
}
