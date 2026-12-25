// estimate.go 提供 Token 估算共享的启发式常量、文本计数与 JSON 小工具。
// 输入/输出估算、Usage 归一与 SSE 观察共用这些纯函数；
// 本文件不承载调用状态、HTTP 写出或持久化逻辑。
package metering

import (
	"bytes"
	"encoding/json"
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

// isJSONNull 判断原始 JSON 是否为字面量 null。
func isJSONNull(raw json.RawMessage) bool {
	// TrimSpace 兼容带格式空白的输入；只有精确小写字面量 null 才算 null。
	return string(bytes.TrimSpace(raw)) == "null"
}

// jsonStringValue 读取 JSON 字符串并报告解码是否成功。
// 除合法字符串外，encoding/json 对字面量 null 解码到 string 也会成功并得到空串，
// 所以 null 返回 ("", true)；需要区分 null 时必须先用 isJSONNull。
func jsonStringValue(raw json.RawMessage) (string, bool) {
	if len(bytes.TrimSpace(raw)) == 0 {
		// nil/空字节代表字段缺失或未提供，直接判为不是字符串。
		return "", false
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		// 数字、布尔、对象、数组等非字符串类型解析失败，错误折叠为布尔结果。
		return "", false
	}
	return value, true
}

// compactJSON 将原始 JSON 压缩为紧凑表示，供计数与工具参数拼接共用。
func compactJSON(raw json.RawMessage) (string, error) {
	var compacted bytes.Buffer
	if err := json.Compact(&compacted, raw); err != nil {
		// Compact 同时校验 JSON 语法并去除结构空白；非法输入保留原始错误给调用方分类。
		return "", err
	}
	// 输出复用该缓冲；字符串内部空白与数字字面量保持原样，只删除结构空白。
	return compacted.String(), nil
}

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
