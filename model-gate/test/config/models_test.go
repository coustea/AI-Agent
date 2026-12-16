package config_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
)

func writeModelsFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "models.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadModelsAndValidateProviders(t *testing.T) {
	path := writeModelsFile(t, `{
  "demo/model": {
    "provider": "nvidia",
    "context_window": 131072,
    "max_output_tokens": 8192,
    "tokenizer": "heuristic",
    "supports_vision": true,
    "supports_tools": true
  }
}`)
	models, err := config.LoadModels(path)
	if err != nil {
		t.Fatal(err)
	}
	spec, ok := models["demo/model"]
	if !ok || spec.ContextWindow != 131072 || spec.MaxOutputTokens != 8192 || !spec.SupportsVision || !spec.SupportsTools {
		t.Fatalf("unexpected models: %+v", models)
	}
	providers := map[string]config.Provider{"nvidia": {BaseURL: "https://upstream.test/v1"}}
	if err := config.ValidateModelProviders(models, providers); err != nil {
		t.Fatalf("valid provider reference rejected: %v", err)
	}
	if err := config.ValidateModelProviders(models, map[string]config.Provider{}); err == nil || !strings.Contains(err.Error(), "unknown provider") {
		t.Fatalf("missing provider reference was not rejected: %v", err)
	}
}

func TestLoadModelsValidation(t *testing.T) {
	valid := func(fields string) string {
		return `{"demo/model":{` + fields + `}}`
	}
	cases := []struct {
		name, content, wantErr string
	}{
		{"empty object", `{}`, "no models configured"},
		{"blank model id", `{" ":{"provider":"p","context_window":10,"max_output_tokens":5,"tokenizer":"heuristic"}}`, "invalid model id"},
		{"missing provider", valid(`"context_window":10,"max_output_tokens":5,"tokenizer":"heuristic"`), "provider is required"},
		{"zero context", valid(`"provider":"p","context_window":0,"max_output_tokens":5,"tokenizer":"heuristic"`), "context_window"},
		{"zero output", valid(`"provider":"p","context_window":10,"max_output_tokens":0,"tokenizer":"heuristic"`), "max_output_tokens"},
		{"output not below context", valid(`"provider":"p","context_window":10,"max_output_tokens":10,"tokenizer":"heuristic"`), "less than context_window"},
		{"missing tokenizer", valid(`"provider":"p","context_window":10,"max_output_tokens":5`), "tokenizer is required"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := config.LoadModels(writeModelsFile(t, tc.content))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("got %v, want error containing %q", err, tc.wantErr)
			}
		})
	}
	if _, err := config.LoadModels(filepath.Join(t.TempDir(), "missing.json")); err == nil {
		t.Fatal("missing models file was not rejected")
	}
	if _, err := config.LoadModels(writeModelsFile(t, `{bad`)); err == nil {
		t.Fatal("malformed models file was not rejected")
	}
}
