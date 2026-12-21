// request.go 集中读取有大小上限的 JSON 请求体，并统一写出解析错误响应。
// 协议边界在这里拒绝未压缩契约之外的 Content-Encoding 与尾随 JSON；
// 解码失败直接写出 413/400 统一信封或 OpenAI 错误体，Handler 只需关心成功路径。
package handler

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

const (
	// maxChatRequestBytes 限制聊天请求体为 64 MiB，容纳多模态内容同时防止无界内存占用。
	maxChatRequestBytes = 64 << 20
	// maxUsageRequestBytes 限制 Usage 批量查询请求体为 1 MiB，仅需容纳 run_ids 列表。
	maxUsageRequestBytes = 1 << 20
	// maxAPIKeyRequestBytes 限制 API Key 管理请求体为 64 KiB，字段只有名称与有效期。
	maxAPIKeyRequestBytes = 64 << 10
	// maxModelRequestBytes 限制模型切换请求体为 64 KiB，仅携带 model 字段。
	maxModelRequestBytes = 64 << 10
)

// decodeJSONBody 最多读取 limit 字节并解码一个 JSON 请求体到 dst。
// limit 为正的字节上限，dst 必须是非 nil 指针；调用成功时请求体已被完整消费。
// 非 identity 的 Content-Encoding 没有对应解码器，拒绝而不是把压缩字节当 JSON；
// 首个值后必须紧接 EOF，拒绝 "{} {}" 这类多 JSON 请求体。
// 返回 false 表示已写出错误响应，调用方必须立即返回。
func decodeJSONBody(c *gin.Context, limit int64, dst any) bool {
	// 只放行空或 identity；其他编码没有对应解码器，继续读取会把压缩字节误当 JSON 且难以按明文大小限流。
	if encoding := strings.TrimSpace(c.GetHeader("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
		response.Error(c, http.StatusBadRequest, "invalid request body")
		return false
	}
	// MaxBytesReader 在读取超过 limit 字节时中断并返回 MaxBytesError，避免把超大请求体整个读入内存。
	body, err := io.ReadAll(http.MaxBytesReader(c.Writer, c.Request.Body, limit))
	if err != nil {
		// 超出上限映射为 413，其他读取错误（如连接中断）映射为 400；两种情况都已写出响应，调用方直接返回。
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			response.Error(c, http.StatusRequestEntityTooLarge, "request body too large")
		} else {
			response.Error(c, http.StatusBadRequest, "invalid request body")
		}
		return false
	}
	// 在已读取的有限字节上创建流式解码器，不依赖请求体可重读。
	decoder := json.NewDecoder(bytes.NewReader(body))
	if err := decoder.Decode(dst); err != nil {
		// 语法错误、类型不匹配或空请求体等解码失败统一返回 400。
		response.Error(c, http.StatusBadRequest, "invalid request body")
		return false
	}
	// 再解码一个值必须立即遇到 io.EOF，拒绝尾随内容，避免不同组件对请求边界理解不一致。
	if err := decoder.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		response.Error(c, http.StatusBadRequest, "invalid request body")
		return false
	}
	return true
}
