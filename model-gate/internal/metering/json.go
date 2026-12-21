// json.go 提供 Token 估算与响应解析共用的 JSON 小工具。
package metering

import (
	"bytes"
	"encoding/json"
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
