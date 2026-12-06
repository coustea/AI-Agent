// proxy_test.go 通过表驱动测试验证供应商根地址的合法性检查和对话接口路径拼接。

package relay

import "testing"

// TestChatCompletionsURL 验证合法地址的目标路径，并检查不受支持的 URL 配置会被拒绝。
func TestChatCompletionsURL(t *testing.T) {
	// 同时覆盖根地址、带 API 前缀的合法地址，以及不允许出现在配置中的 URL 组成部分。
	for _, tc := range []struct{ name, baseURL, wantPath string }{
		{"root", "https://upstream.test", "/chat/completions"},
		{"API prefix", "https://upstream.test/api/v1/", "/api/v1/chat/completions"},
		{"full endpoint", "https://upstream.test/v1/chat/completions/", ""},
		{"missing URL", " ", ""},
		{"missing host", "/v1", ""},
		{"unsupported scheme", "ftp://upstream.test", ""},
		{"embedded credentials", "https://user@upstream.test", ""},
		{"query", "https://upstream.test/v1?region=test", ""},
		{"fragment", "https://upstream.test/v1#chat", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			target, err := chatCompletionsURL(tc.baseURL)
			// 空的预期路径表示该输入必须被拒绝，防止错误配置进入代理初始化。
			if tc.wantPath == "" {
				if err == nil {
					t.Fatalf("expected %q to be rejected", tc.baseURL)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			// 合法输入必须恰好追加一次接口路径，并保留原有 API 前缀。
			if target.Path != tc.wantPath {
				t.Errorf("got path %q, want %q", target.Path, tc.wantPath)
			}
		})
	}
}
