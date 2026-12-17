// request.go centralizes bounded JSON request reading for HTTP handlers.
// It enforces one body limit, rejects trailing JSON and unsupported content
// encodings, and keeps parsing errors separate from handler-level validation.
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
	maxChatRequestBytes     = 64 << 20
	maxTokenizeRequestBytes = 64 << 20
	maxUsageRequestBytes    = 1 << 20
	maxAPIKeyRequestBytes   = 64 << 10
)

var (
	errBodyTooLarge        = errors.New("request body too large")
	errUnsupportedEncoding = errors.New("unsupported content encoding")
	errInvalidBody         = errors.New("invalid request body")
)

// decodeJSONBody reads at most limit bytes, decodes exactly one JSON value and
// returns the exact bytes for consumers that must fingerprint the request.
// strict enables DisallowUnknownFields for small request DTOs; large free-form
// Chat/Tokenize requests deliberately stay maps so unknown context fields can
// be counted instead of silently ignored.
func decodeJSONBody(c *gin.Context, limit int64, dst any, strict bool) ([]byte, error) {
	if encoding := strings.TrimSpace(c.GetHeader("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
		return nil, errUnsupportedEncoding
	}
	body, err := io.ReadAll(http.MaxBytesReader(c.Writer, c.Request.Body, limit))
	if err != nil {
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			return nil, errBodyTooLarge
		}
		return nil, errInvalidBody
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	if strict {
		decoder.DisallowUnknownFields()
	}
	if err := decoder.Decode(dst); err != nil {
		return nil, errInvalidBody
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return nil, errInvalidBody
	}
	return body, nil
}

// respondBodyError maps shared body failures to stable 413/400 responses.
func respondBodyError(c *gin.Context, err error) {
	switch {
	case errors.Is(err, errBodyTooLarge):
		response.Error(c, http.StatusRequestEntityTooLarge, "request body too large")
	case errors.Is(err, errUnsupportedEncoding):
		response.Error(c, http.StatusBadRequest, "unsupported content encoding")
	default:
		response.Error(c, http.StatusBadRequest, "invalid request body")
	}
}
