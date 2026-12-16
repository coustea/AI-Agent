// token.go 提供模型规格查询与输入 Token 估算接口。
package handler

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/token"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

type modelSpecResponse struct {
	Model           string `json:"model"`
	ContextWindow   int    `json:"context_window"`
	MaxOutputTokens int    `json:"max_output_tokens"`
	Tokenizer       string `json:"tokenizer"`
	SupportsVision  bool   `json:"supports_vision"`
	SupportsTools   bool   `json:"supports_tools"`
}

// Tokenize 处理 POST /v1/tokenize，返回估算输入 Token 与模型规格。
func Tokenize(tokens *token.Service, baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		var req token.TokenizeRequest
		decoder := json.NewDecoder(c.Request.Body)
		if err := decoder.Decode(&req); err != nil {
			response.Error(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if strings.TrimSpace(req.Model) == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}

		result, err := tokens.Tokenize(req)
		if err != nil {
			switch {
			case errors.Is(err, token.ErrModelNotFound):
				response.Error(c, http.StatusNotFound, "model not found")
			case errors.Is(err, token.ErrUnsupportedTokenizer):
				response.Error(c, http.StatusUnprocessableEntity, "tokenizer is not supported for this model")
			case errors.Is(err, token.ErrUnsupportedMedia):
				response.Error(c, http.StatusUnprocessableEntity, err.Error())
			case errors.Is(err, token.ErrInvalidRequest):
				response.Error(c, http.StatusBadRequest, err.Error())
			default:
				log.Error("tokenize failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
				response.Error(c, http.StatusInternalServerError, "tokenize failed")
			}
			return
		}
		c.JSON(http.StatusOK, result)
	}
}

// ModelSpec 处理 GET /v1/models/spec?model=...，返回模型客观能力规格。
func ModelSpec(tokens *token.Service, baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		model := strings.TrimSpace(c.Query("model"))
		if model == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}
		spec, err := tokens.Spec(model)
		if err != nil {
			if errors.Is(err, token.ErrModelNotFound) {
				response.Error(c, http.StatusNotFound, "model not found")
				return
			}
			log.Error("query model spec failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
			response.Error(c, http.StatusInternalServerError, "failed to query model spec")
			return
		}
		c.JSON(http.StatusOK, modelSpecResponse{
			Model:           model,
			ContextWindow:   spec.ContextWindow,
			MaxOutputTokens: spec.MaxOutputTokens,
			Tokenizer:       spec.Tokenizer,
			SupportsVision:  spec.SupportsVision,
			SupportsTools:   spec.SupportsTools,
		})
	}
}
