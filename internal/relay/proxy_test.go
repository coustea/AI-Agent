package relay

import "testing"

func TestChatCompletionsURL(t *testing.T) {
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
			if tc.wantPath == "" {
				if err == nil {
					t.Fatalf("expected %q to be rejected", tc.baseURL)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if target.Path != tc.wantPath {
				t.Errorf("got path %q, want %q", target.Path, tc.wantPath)
			}
		})
	}
}
