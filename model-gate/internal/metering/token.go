// token.go 提供共享的 heuristic Token 计数常量与文本换算。
// 输入契约解析在 input.go，输出累加与估算在 output.go，预算策略在 context.go。
package metering

import (
	"math"
	"unicode/utf8"
)

const (
	// 网关唯一内置的估算器名称，写入估算响应 usage 对象的 estimation_method 字段（仅响应体，不落库）。
	heuristicTokenizer = "heuristic"

	// 每条消息的固定结构开销 Token。
	messageOverheadTokens = 12
	// 单个图片内容块的固定估算 Token。
	imageEstimateTokens = 1024
)

// countText 按 ASCII 约 4 字符 1 Token、非 ASCII 约 1.5 Token 估算文本。
func countText(text string) int {
	if text == "" {
		// 空串无内容，直接返回 0 避免无意义计算。
		return 0
	}
	// 按 Unicode 码点计数而非 UTF-8 字节，防止多字节文本被按字节高估。
	total := utf8.RuneCountInString(text)
	nonASCII := 0
	for _, r := range text {
		// 统计大于 127 的字符，供下面采用更高的非 ASCII 系数。
		if r > 127 {
			nonASCII++
		}
	}
	// ASCII 按 4 字符 1 Token、非 ASCII 按 1.5 Token 估算，合计后只向上取整一次，
	// 避免逐段取整累计偏差，同时保证极短非空文本至少计 1 Token。
	return int(math.Ceil(float64(total-nonASCII)/4 + float64(nonASCII)*1.5))
}
