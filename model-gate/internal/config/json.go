// json.go 负责以严格模式读取 JSON 配置文件，拒绝未知字段、类型错误和尾部残留数据。
// 本文件只负责文件读取与严格解码，不展开环境变量，也不做业务语义校验。
package config

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

// decodeJSONFile 读取并严格解码一个完整 JSON 文件，确保启动阶段暴露配置拼写和类型错误。
// path 必须是可读取的文件路径，dst 应指向与文件结构匹配且可写的目标。
// 未知字段、类型不匹配、语法错误以及首个 JSON 值之后的任何残留内容都会返回错误；
// 不展开环境变量、不校验字段语义，也不限制文件大小。
func decodeJSONFile(path string, dst any) error {
	// 一次性读入完整文件，便于区分合法结束与首个 JSON 值之后的尾部残留。
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("read file: %w", err)
	}
	// 使用 Decoder 而非 json.Unmarshal，是为了启用 DisallowUnknownFields 严格模式。
	decoder := json.NewDecoder(bytes.NewReader(data))
	// 拒绝未知字段，防止拼错的配置键被静默忽略并拖到运行期才暴露问题。
	decoder.DisallowUnknownFields()
	// 解码到目标结构；语法错误或字段类型不匹配都在这里包装返回。
	if err := decoder.Decode(dst); err != nil {
		return fmt.Errorf("decode json: %w", err)
	}
	// 再尝试读取一个值：只有 io.EOF 才能证明输入恰好结束于首个完整 JSON 值。
	var trailing any
	// 尾部存在第二个 JSON 值或畸形残余内容时一律拒绝，避免多份配置被静默忽略。
	if err := decoder.Decode(&trailing); err != io.EOF {
		return fmt.Errorf("decode json: unexpected trailing data")
	}
	return nil
}
