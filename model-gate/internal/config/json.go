// json.go 负责以严格模式读取 JSON 配置文件，拒绝未知字段、类型错误和尾部残留数据。
package config

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

// decodeJSONFile 读取并严格解码一个完整 JSON 文件，确保启动阶段暴露配置拼写和类型错误。
func decodeJSONFile(path string, dst any) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("read file: %w", err)
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(dst); err != nil {
		return fmt.Errorf("decode json: %w", err)
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return fmt.Errorf("decode json: unexpected trailing data")
	}
	return nil
}
