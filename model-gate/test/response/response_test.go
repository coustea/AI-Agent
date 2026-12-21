// response_test.go 验证普通接口 Success/Error 信封、聊天协议 OpenAI 错误体与上游非 2xx 错误归一化。
package response_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// init 将 Gin 设为测试模式，关闭调试输出并固定测试期路由行为。
func init() {
	gin.SetMode(gin.TestMode)
}

// decodeErrorBody 将响应体解码为 ErrorBody；解码失败立即终止测试，供统一错误体断言复用。
func decodeErrorBody(t *testing.T, body []byte) response.ErrorBody {
	t.Helper()
	var decoded response.ErrorBody
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatalf("decode error body %q: %v", body, err)
	}
	return decoded
}

// testContext 构造带 GET /test 请求的 Gin 测试上下文，测试替身将响应写入 w。
func testContext(w http.ResponseWriter) *gin.Context {
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequest(http.MethodGet, "/test", nil)
	return c
}

// TestSuccessWritesUnifiedEnvelopeAndHeaders 验证 Success 写出统一成功信封与精确长度，
// 并清除预置的编码/传输头，避免代理链路上残留头污染响应。
func TestSuccessWritesUnifiedEnvelopeAndHeaders(t *testing.T) {
	rec := httptest.NewRecorder()
	// 预置 gzip 与 chunked 头，模拟中间件或上游遗留的编码信息，确认会被 Success 清理。
	rec.Header().Set("Content-Encoding", "gzip")
	rec.Header().Set("Transfer-Encoding", "chunked")
	c := testContext(rec)

	// 传入具名 JSON 结构，锁定 data 字段及其序列化顺序。
	response.Success(c, http.StatusOK, struct {
		Status string `json:"status"`
	}{Status: "ok"})

	// 成功信封固定 code=0、message=ok，且负载紧凑无多余空白。
	const wantBody = `{"code":0,"message":"ok","data":{"status":"ok"}}`
	if rec.Code != http.StatusOK || rec.Body.String() != wantBody {
		t.Fatalf("got %d %s, want 200 %s", rec.Code, rec.Body.String(), wantBody)
	}
	header := rec.Header()
	// 响应头固定输出 application/json; charset=utf-8，锁定统一 JSON 内容类型契约。
	if got := header.Get("Content-Type"); got != "application/json; charset=utf-8" {
		t.Fatalf("Content-Type = %q", got)
	}
	// Content-Length 必须等于实际写入字节数，防止截断或误判分块。
	if got := header.Get("Content-Length"); got != strconv.Itoa(len(wantBody)) {
		t.Fatalf("Content-Length = %q, want %d", got, len(wantBody))
	}
	// Content-Encoding 残留会导致客户端按旧编码解压已写出的 JSON；Transfer-Encoding 残留会与新 Content-Length 冲突并破坏分帧。
	if header.Get("Content-Encoding") != "" || header.Get("Transfer-Encoding") != "" {
		t.Fatalf("stale encoding headers were not removed: %v", header)
	}
}

// TestSuccessReturnsErrorEnvelopeWhenEncodingFails 验证 Success 在负载序列化失败时回退为 500 统一错误信封。
func TestSuccessReturnsErrorEnvelopeWhenEncodingFails(t *testing.T) {
	rec := httptest.NewRecorder()
	c := testContext(rec)
	// chan 无法编码为 JSON，用于强制进入编码失败分支。
	response.Success(c, http.StatusOK, make(chan int))

	// 回退响应仍保持 code/message/data 结构，data 固定为 null。
	const want = `{"code":500,"message":"internal server error","data":null}`
	if rec.Code != http.StatusInternalServerError || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 500 %s", rec.Code, rec.Body.String(), want)
	}
	// 即使编码失败，回退错误体也必须声明 JSON 类型。
	if got := rec.Header().Get("Content-Type"); got != "application/json; charset=utf-8" {
		t.Fatalf("Content-Type = %q", got)
	}
}

// TestErrorWritesEnvelopeForNormalRoutes 验证普通路由的 Error 对代表性 4xx/5xx 状态输出统一错误信封。
func TestErrorWritesEnvelopeForNormalRoutes(t *testing.T) {
	// 覆盖客户端与服务器错误，确认 code 等于 HTTP 状态且 message 原样透出。
	cases := []struct {
		status  int
		message string
	}{
		{http.StatusBadRequest, "bad input"},
		{http.StatusUnauthorized, "Invalid API Key"},
		{http.StatusNotFound, "model not found"},
		{http.StatusInternalServerError, "internal server error"},
	}
	for _, tc := range cases {
		rec := httptest.NewRecorder()
		// 每个用例使用独立 recorder 与上下文，避免状态在迭代间互相污染。
		c := testContext(rec)
		response.Error(c, tc.status, tc.message)
		// 普通路由信封中 code 复用 HTTP 状态码，data 固定为 null。
		want := `{"code":` + strconv.Itoa(tc.status) + `,"message":"` + tc.message + `","data":null}`
		if rec.Code != tc.status || rec.Body.String() != want {
			t.Fatalf("status %d: got %d %s, want %s", tc.status, rec.Code, rec.Body.String(), want)
		}
	}
}

// TestErrorWritesOpenAIErrorForMarkedChatRoute 验证挂载 UseOpenAIErrors 的聊天路由把 Error 转为单层 OpenAI 错误体。
func TestErrorWritesOpenAIErrorForMarkedChatRoute(t *testing.T) {
	engine := gin.New()
	// 在 /v1/chat/completions 挂载错误格式中间件，再触发 Error，模拟聊天路由的真实装配。
	engine.POST("/v1/chat/completions", response.UseOpenAIErrors, func(c *gin.Context) {
		response.Error(c, http.StatusBadRequest, "bad input")
	})
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil))
	// 聊天路由只返回 error 对象，不包裹统一信封，且 400 映射为 invalid_request_error。
	const want = `{"error":{"message":"bad input","type":"invalid_request_error"}}`
	if rec.Code != http.StatusBadRequest || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 400 %s", rec.Code, rec.Body.String(), want)
	}
}

// TestOpenAIErrorUsesSingleShapeAndTypeMapping 验证 OpenAIError 保留 HTTP 状态、按状态映射错误 type、
// 透传非空 code，并在 code 为空时省略该字段。
func TestOpenAIErrorUsesSingleShapeAndTypeMapping(t *testing.T) {
	cases := []struct {
		status  int
		message string
		code    string
		want    response.ErrorDetail
	}{
		// 400 映射 invalid_request_error，并保留调用方提供的具体 code。
		{http.StatusBadRequest, "bad input", "context_length_exceeded", response.ErrorDetail{Message: "bad input", Type: "invalid_request_error", Code: "context_length_exceeded"}},
		// 401 虽为鉴权失败，对外聊天错误仍归入 invalid_request_error。
		{http.StatusUnauthorized, "Invalid API Key", "", response.ErrorDetail{Message: "Invalid API Key", Type: "invalid_request_error"}},
		// 429 映射 rate_limit_error，提示客户端按限流处理。
		{http.StatusTooManyRequests, "rate limit exceeded", "", response.ErrorDetail{Message: "rate limit exceeded", Type: "rate_limit_error"}},
		// 502 映射 upstream_error，区分网关自身故障与上游调用失败。
		{http.StatusBadGateway, "upstream request failed", "", response.ErrorDetail{Message: "upstream request failed", Type: "upstream_error"}},
		// 503 例（Usage 状态不可用）映射为 internal_error；映射仅按状态码归类，不识别业务含义。
		{http.StatusServiceUnavailable, "usage state unavailable", "", response.ErrorDetail{Message: "usage state unavailable", Type: "internal_error"}},
		// 500 映射 internal_error；用例使用通用文案，响应层原样透传调用方消息。
		{http.StatusInternalServerError, "internal server error", "", response.ErrorDetail{Message: "internal server error", Type: "internal_error"}},
	}
	for _, tc := range cases {
		rec := httptest.NewRecorder()
		// 直接调用底层写出函数，绕过 gin 上下文逐项校验状态码与解码后的错误细节。
		response.OpenAIError(rec, tc.status, tc.message, tc.code)
		if rec.Code != tc.status {
			t.Fatalf("status %d: got %d", tc.status, rec.Code)
		}
		if decoded := decodeErrorBody(t, rec.Body.Bytes()); decoded.Error != tc.want {
			t.Fatalf("status %d: got %+v, want %+v", tc.status, decoded.Error, tc.want)
		}
		// 空 code 不得序列化为 "code":""，避免客户端误判具体错误子类型。
		if tc.code == "" && strings.Contains(rec.Body.String(), `"code"`) {
			t.Fatalf("status %d: empty code must be omitted: %s", tc.status, rec.Body.String())
		}
	}
}

// TestNormalizeUpstreamError 验证上游非 2xx 响应体按多种错误形状归一化为客户端 OpenAI 错误体，
// 覆盖状态码改写、消息提取、错误码转换与未知格式回退。
func TestNormalizeUpstreamError(t *testing.T) {
	cases := []struct {
		name       string
		status     int
		body       string
		wantStatus int
		want       response.ErrorDetail
	}{
		{
			// 顶层 error 为字符串时直接作为消息，并标记 upstream_error。
			name:       "string error field",
			status:     http.StatusServiceUnavailable,
			body:       `{"error":"busy"}`,
			wantStatus: http.StatusServiceUnavailable,
			want:       response.ErrorDetail{Message: "busy", Type: "upstream_error"},
		},
		{
			// 嵌套 error.type 被忽略，type 按 HTTP 400 重新映射，但字符串 code 保留。
			name:       "OpenAI nested error with code",
			status:     http.StatusBadRequest,
			body:       `{"error":{"message":"model rejected input","type":"ignored","code":"invalid_model"}}`,
			wantStatus: http.StatusBadRequest,
			want:       response.ErrorDetail{Message: "model rejected input", Type: "invalid_request_error", Code: "invalid_model"},
		},
		{
			// 数值型 code 转为字符串保留，避免类型差异导致消息丢失。
			name:       "OpenAI nested error with numeric code keeps message",
			status:     http.StatusBadRequest,
			body:       `{"error":{"message":"model rejected input","code":400}}`,
			wantStatus: http.StatusBadRequest,
			want:       response.ErrorDetail{Message: "model rejected input", Type: "invalid_request_error", Code: "400"},
		},
		{
			// 顶层 message 加数值 code 的扁平结构也需兼容并提取错误码。
			name:       "flat numeric code",
			status:     http.StatusBadRequest,
			body:       `{"message":"bad input","code":422}`,
			wantStatus: http.StatusBadRequest,
			want:       response.ErrorDetail{Message: "bad input", Type: "invalid_request_error", Code: "422"},
		},
		{
			// 429 即使只有 message 字段也映射为 rate_limit_error。
			name:       "rate limit message",
			status:     http.StatusTooManyRequests,
			body:       `{"message":"slow down"}`,
			wantStatus: http.StatusTooManyRequests,
			want:       response.ErrorDetail{Message: "slow down", Type: "rate_limit_error"},
		},
		{
			// 非 JSON 文本无法提取消息，使用含上游状态码的固定回退文案。
			name:       "non JSON fallback",
			status:     http.StatusInternalServerError,
			body:       `plain text`,
			wantStatus: http.StatusInternalServerError,
			want:       response.ErrorDetail{Message: "upstream returned status 500", Type: "upstream_error"},
		},
		{
			// 3xx 重定向不是有效聊天错误，状态归一化为 502 并提取 detail 消息。
			name:       "redirect normalized to 502",
			status:     http.StatusFound,
			body:       `{"detail":"moved elsewhere"}`,
			wantStatus: http.StatusBadGateway,
			want:       response.ErrorDetail{Message: "moved elsewhere", Type: "upstream_error"},
		},
		{
			// 空响应体回退为固定状态码文案，保证错误体始终可解码。
			name:       "empty body fallback",
			status:     http.StatusBadGateway,
			body:       ``,
			wantStatus: http.StatusBadGateway,
			want:       response.ErrorDetail{Message: "upstream returned status 502", Type: "upstream_error"},
		},
		{
			// 合法但不含错误字段的 JSON 使用回退文案，避免透传未知结构。
			name:       "unrecognized JSON falls back",
			status:     http.StatusInternalServerError,
			body:       `{"result":"unchanged"}`,
			wantStatus: http.StatusInternalServerError,
			want:       response.ErrorDetail{Message: "upstream returned status 500", Type: "upstream_error"},
		},
	}
	for _, tc := range cases {
		// 每个场景独立子测试，便于定位具体归一化规则回归。
		t.Run(tc.name, func(t *testing.T) {
			status, body := response.NormalizeUpstreamError(tc.status, []byte(tc.body))
			if status != tc.wantStatus {
				t.Fatalf("status = %d, want %d", status, tc.wantStatus)
			}
			// 同时校验归一化后的 HTTP 状态与 OpenAI 错误体字段。
			if got := decodeErrorBody(t, body); got.Error != tc.want {
				t.Fatalf("got %+v, want %+v", got.Error, tc.want)
			}
		})
	}
}

// TestNormalizeUpstreamErrorBoundsMessageAndCode 验证超长上游消息与错误码被截断，且消息截断保持 UTF-8 合法。
func TestNormalizeUpstreamErrorBoundsMessageAndCode(t *testing.T) {
	// 构造 600 个多字节汉字与 100 字节 code，确认长度限制按 rune 而非字节计算。
	raw := `{"message":"` + strings.Repeat("你", 600) + `","code":"` + strings.Repeat("c", 100) + `"}`
	_, body := response.NormalizeUpstreamError(http.StatusBadRequest, []byte(raw))
	decoded := decodeErrorBody(t, body)
	// 消息必须截为 512 个合法 rune，不能切开多字节字符导致乱码。
	if !utf8.ValidString(decoded.Error.Message) || utf8.RuneCountInString(decoded.Error.Message) != 512 {
		t.Fatalf("message was not bounded to valid 512 runes: %d", utf8.RuneCountInString(decoded.Error.Message))
	}
	// code 上限为 64 个 rune，防止超长错误码撑大响应体。
	if utf8.RuneCountInString(decoded.Error.Code) != 64 {
		t.Fatalf("code length = %d, want 64", utf8.RuneCountInString(decoded.Error.Code))
	}
}
