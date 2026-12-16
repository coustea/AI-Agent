// Package token 提供模型规格查询与统一的输入/输出 Token 估算服务。
package token

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/config"
)

const (
	messageOverheadTokens = 12
	imageEstimateTokens   = 1024
)

var (
	ErrModelNotFound        = errors.New("model not found")
	ErrUnsupportedTokenizer = errors.New("tokenizer not supported")
	ErrUnsupportedMedia     = errors.New("media input not supported")
	ErrInvalidRequest       = errors.New("invalid tokenize request")
)

// Tokenizer 计算纯文本 Token 数；Estimated 为 true 表示结果是显式近似值。
type Tokenizer interface {
	Name() string
	CountText(text string) int
	Estimated() bool
}

type heuristicTokenizer struct{}

func (heuristicTokenizer) Name() string { return "heuristic" }
func (heuristicTokenizer) Estimated() bool {
	return true
}

// CountText 按 ASCII 约 4 字符 1 Token、非 ASCII 约 1.5 Token 显式估算。
func (heuristicTokenizer) CountText(text string) int {
	if text == "" {
		return 0
	}
	total := utf8.RuneCountInString(text)
	nonASCII := 0
	for _, r := range text {
		if r > 127 {
			nonASCII++
		}
	}
	return int(math.Ceil(float64(total-nonASCII)/4 + float64(nonASCII)*1.5))
}

var tokenizers = map[string]func() Tokenizer{
	"heuristic": func() Tokenizer { return heuristicTokenizer{} },
}

func resolveTokenizer(name string) (Tokenizer, error) {
	factory, ok := tokenizers[strings.TrimSpace(name)]
	if !ok {
		return nil, fmt.Errorf("%w: %s", ErrUnsupportedTokenizer, name)
	}
	return factory(), nil
}

// MediaInfo 说明多模态输入的估算口径，不冒充供应商精确 Token 数。
type MediaInfo struct {
	Images int  `json:"images"`
	Tokens int  `json:"tokens"`
	Exact  bool `json:"exact"`
}

// TokenizeRequest 是 /v1/tokenize 的请求结构，messages 与 tools 保留原始 OpenAI 结构。
type TokenizeRequest struct {
	Model    string            `json:"model"`
	Messages []json.RawMessage `json:"messages"`
	Tools    []json.RawMessage `json:"tools,omitempty"`
}

// TokenizeResult 返回输入 Token 总估算、模型规格与逐条消息估算，供调用端拆分展示。
type TokenizeResult struct {
	Model            string    `json:"model"`
	InputTokens      int       `json:"input_tokens"`
	ContextWindow    int       `json:"context_window"`
	MaxOutputTokens  int       `json:"max_output_tokens"`
	Tokenizer        string    `json:"tokenizer"`
	Estimated        bool      `json:"estimated"`
	EstimationMethod string    `json:"estimation_method"`
	MessageTokens    []int     `json:"message_tokens"`
	ToolTokens       int       `json:"tool_tokens"`
	Media            MediaInfo `json:"media"`
}

// Service 持有模型规格目录并按模型选择 Tokenizer。
type Service struct {
	models map[string]config.ModelSpec
}
