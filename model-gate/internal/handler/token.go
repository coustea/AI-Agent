// token.go 提供模型规格查询与输入 Token 估算接口。
package handler

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

type modelSpecResponse struct {
	Model           string                `json:"model"`
	ContextWindow   int                   `json:"context_window"`
	MaxOutputTokens int                   `json:"max_output_tokens"`
	InputBudget     int                   `json:"input_budget"`
	Tokenizer       string                `json:"tokenizer"`
	SupportsVision  bool                  `json:"supports_vision"`
	SupportsTools   bool                  `json:"supports_tools"`
	RequestProfile  string                `json:"request_profile"`
	Thinking        config.ThinkingConfig `json:"thinking"`
}

type modelListResponse struct {
	Models []model.ModelInfo `json:"models"`
}

// ListModels 处理 GET /v1/models，返回可选模型及其 Provider 与能力摘要。
func ListModels(gateway *model.Gateway) gin.HandlerFunc {
	return func(c *gin.Context) {
		c.JSON(http.StatusOK, modelListResponse{Models: gateway.ListModels()})
	}
}

// Tokenize 处理 POST /v1/tokenize，返回估算输入 Token 与模型规格。
func Tokenize(gateway *model.Gateway, baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		var fields map[string]json.RawMessage
		if _, err := decodeJSONBody(c, maxTokenizeRequestBytes, &fields, false); err != nil {
			respondBodyError(c, err)
			return
		}
		if fields == nil {
			response.Error(c, http.StatusBadRequest, "invalid request body")
			return
		}
		modelName, ok := fields["model"]
		var name string
		if !ok || json.Unmarshal(modelName, &name) != nil || strings.TrimSpace(name) == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}
		name = strings.TrimSpace(name)
		fields["model"] = mustJSONString(name)

		result, err := gateway.Tokenize(name, fields)
		if err != nil {
			switch {
			case errors.Is(err, model.ErrModelNotFound):
				response.Error(c, http.StatusNotFound, "model not found")
			case errors.Is(err, metering.ErrUnsupportedTokenizer):
				response.Error(c, http.StatusUnprocessableEntity, "tokenizer is not supported for this model")
			case errors.Is(err, metering.ErrUnsupportedMedia), errors.Is(err, metering.ErrUnsupportedTools):
				response.Error(c, http.StatusUnprocessableEntity, err.Error())
			case errors.Is(err, metering.ErrInvalidRequest):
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
func ModelSpec(gateway *model.Gateway, baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		modelName := strings.TrimSpace(c.Query("model"))
		if modelName == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}
		target, budget, err := gateway.ResolveModel(modelName)
		if err != nil {
			if errors.Is(err, model.ErrModelNotFound) {
				response.Error(c, http.StatusNotFound, "model not found")
				return
			}
			log.Error("query model spec failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
			response.Error(c, http.StatusInternalServerError, "failed to query model spec")
			return
		}
		c.JSON(http.StatusOK, modelSpecResponse{
			Model:           modelName,
			ContextWindow:   target.Spec.ContextWindow,
			MaxOutputTokens: target.Spec.MaxOutputTokens,
			InputBudget:     budget,
			Tokenizer:       target.Spec.Tokenizer,
			SupportsVision:  target.Spec.SupportsVision,
			SupportsTools:   target.Spec.SupportsTools,
			RequestProfile:  target.Spec.RequestProfile,
			Thinking:        target.Spec.Thinking,
		})
	}
}
