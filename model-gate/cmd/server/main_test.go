// main_test.go 验证主入口使用的标准库 HTTP 服务配置与优雅关闭语义。
package main

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestNewHTTPServerTransportLimits(t *testing.T) {
	server := newHTTPServer("127.0.0.1:0", http.NewServeMux())
	if server.ReadHeaderTimeout != serverReadHeaderTimeout || server.ReadHeaderTimeout <= 0 {
		t.Fatalf("unexpected ReadHeaderTimeout: %v", server.ReadHeaderTimeout)
	}
	if server.IdleTimeout != serverIdleTimeout || server.IdleTimeout <= 0 {
		t.Fatalf("unexpected IdleTimeout: %v", server.IdleTimeout)
	}
	if server.MaxHeaderBytes != serverMaxHeaderBytes || server.MaxHeaderBytes <= 0 {
		t.Fatalf("unexpected MaxHeaderBytes: %d", server.MaxHeaderBytes)
	}
	if server.WriteTimeout != 0 {
		t.Fatalf("WriteTimeout must remain unset for long SSE responses, got %v", server.WriteTimeout)
	}
}

func TestGracefulShutdownDrainsActiveRequest(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	finished := make(chan struct{})
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		_, _ = io.WriteString(w, "done")
		close(finished)
	})
	server := newHTTPServer("127.0.0.1:0", handler)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	serveErr := make(chan error, 1)
	go func() { serveErr <- server.Serve(listener) }()
	t.Cleanup(func() { _ = server.Close() })

	responseErr := make(chan error, 1)
	go func() {
		resp, err := http.Get("http://" + listener.Addr().String())
		if err != nil {
			responseErr <- err
			return
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		responseErr <- nil
	}()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("request did not reach the handler")
	}

	shutdownDone := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		shutdownDone <- server.Shutdown(ctx)
	}()
	select {
	case err := <-shutdownDone:
		t.Fatalf("Shutdown returned before an active request drained: %v", err)
	case <-time.After(50 * time.Millisecond):
	}
	close(release)
	select {
	case err := <-shutdownDone:
		if err != nil {
			t.Fatalf("graceful shutdown failed: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("Shutdown did not complete after the active request finished")
	}
	if err := <-responseErr; err != nil {
		t.Fatalf("in-flight request failed during graceful shutdown: %v", err)
	}
	select {
	case <-finished:
	default:
		t.Fatal("handler did not finish before Shutdown returned")
	}
	select {
	case err := <-serveErr:
		if !errors.Is(err, http.ErrServerClosed) {
			t.Fatalf("Serve returned %v, want http.ErrServerClosed", err)
		}
	case <-time.After(time.Second):
		t.Fatal("Serve did not return after Shutdown")
	}
}
