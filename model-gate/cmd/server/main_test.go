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

// TestNewHTTPServerTransportLimits 验证 newHTTPServer 写入统一的非零传输限制，
// 并保持 WriteTimeout 为零以允许长时间运行的 SSE 流式响应。
func TestNewHTTPServerTransportLimits(t *testing.T) {
	// 不实际绑定端口，只检查构造函数写入 http.Server 的字段值。
	server := newHTTPServer("127.0.0.1:0", http.NewServeMux())
	// 读取头超时、空闲超时与头部大小上限必须非零且与包级常量一致。
	if server.ReadHeaderTimeout != serverReadHeaderTimeout || server.ReadHeaderTimeout <= 0 {
		t.Fatalf("unexpected ReadHeaderTimeout: %v", server.ReadHeaderTimeout)
	}
	if server.IdleTimeout != serverIdleTimeout || server.IdleTimeout <= 0 {
		t.Fatalf("unexpected IdleTimeout: %v", server.IdleTimeout)
	}
	if server.MaxHeaderBytes != serverMaxHeaderBytes || server.MaxHeaderBytes <= 0 {
		t.Fatalf("unexpected MaxHeaderBytes: %d", server.MaxHeaderBytes)
	}
	// 写超时为零是流式响应的硬约束：非零值会在长 SSE 响应中途切断连接。
	if server.WriteTimeout != 0 {
		t.Fatalf("WriteTimeout must remain unset for long SSE responses, got %v", server.WriteTimeout)
	}
}

// TestGracefulShutdownDrainsActiveRequest 验证 Shutdown 会等待活跃请求完成响应写入后才返回，
// 期间客户端请求正常结束，且 Serve 最终以 http.ErrServerClosed 退出。
func TestGracefulShutdownDrainsActiveRequest(t *testing.T) {
	// 三个通道把请求进入、人工释放与响应写完的时序显式同步，避免依赖固定 sleep 猜测。
	started := make(chan struct{})
	release := make(chan struct{})
	finished := make(chan struct{})
	// 处理函数进入后阻塞，确保 Shutdown 发起时一定存在尚未完成的请求。
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		_, _ = io.WriteString(w, "done")
		close(finished)
	})
	server := newHTTPServer("127.0.0.1:0", handler)
	// 监听随机端口，避免与其他测试或本地服务发生端口冲突。
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	// Serve 在后台运行，缓冲错误通道保证协程发送退出结果时不会阻塞。
	serveErr := make(chan error, 1)
	go func() { serveErr <- server.Serve(listener) }()
	// 无论测试成功或失败都关闭服务，防止监听套接字泄漏。
	t.Cleanup(func() { _ = server.Close() })

	// 客户端请求放在独立协程，主协程通过 started 确认请求已进入处理函数。
	responseErr := make(chan error, 1)
	go func() {
		resp, err := http.Get("http://" + listener.Addr().String())
		if err != nil {
			// 请求失败时把错误交回测试主协程，避免在子协程直接调用 t.Fatal。
			responseErr <- err
			return
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		responseErr <- nil
	}()
	// 等待请求到达处理函数；超时立即失败，避免后续断言建立在错误时序上。
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("request did not reach the handler")
	}

	// Shutdown 在后台执行并带三秒截止时间，主协程负责断言它不会在请求排空前返回。
	shutdownDone := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		shutdownDone <- server.Shutdown(ctx)
	}()
	// 活跃请求仍被 release 阻塞时 Shutdown 必须继续等待；短暂观察窗口内提前返回即失败。
	select {
	case err := <-shutdownDone:
		t.Fatalf("Shutdown returned before an active request drained: %v", err)
	case <-time.After(50 * time.Millisecond):
	}
	// 释放处理函数后，客户端应能完整收到响应，Shutdown 也应随即完成。
	close(release)
	select {
	case err := <-shutdownDone:
		if err != nil {
			t.Fatalf("graceful shutdown failed: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("Shutdown did not complete after the active request finished")
	}
	// 排空期间进行中的请求必须正常结束，不能被 Shutdown 强制中断。
	if err := <-responseErr; err != nil {
		t.Fatalf("in-flight request failed during graceful shutdown: %v", err)
	}
	// 非阻塞检查处理函数已完成：Shutdown 返回时绝不能还有未收尾的响应写入。
	select {
	case <-finished:
	default:
		t.Fatal("handler did not finish before Shutdown returned")
	}
	// Shutdown 完成后 Serve 必须退出并返回 http.ErrServerClosed。
	select {
	case err := <-serveErr:
		if !errors.Is(err, http.ErrServerClosed) {
			t.Fatalf("Serve returned %v, want http.ErrServerClosed", err)
		}
	case <-time.After(time.Second):
		t.Fatal("Serve did not return after Shutdown")
	}
}
