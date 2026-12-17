// usage.go 提供单 Run 查询与批量历史查询接口，按 API Key 隔离聚合结果。
package handler

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

const maxUsageQueryRunIDs = 100

// RunUsage 处理 GET /v1/usage/runs/:run，返回当前 API Key 下单 Run 的聚合用量。
func RunUsage(recorder *metering.UsageRecorder) gin.HandlerFunc {
	return func(c *gin.Context) {
		identity, ok := middleware.Identity(c)
		if !ok {
			response.Error(c, http.StatusUnauthorized, "authentication required")
			return
		}
		runID := c.Param("run")
		if !middleware.CallIdentifierPattern.MatchString(runID) {
			response.Error(c, http.StatusBadRequest, "invalid run ID")
			return
		}
		summary, err := recorder.ForRun(c.Request.Context(), identity.APIKeyID, runID)
		if err != nil {
			response.Error(c, http.StatusInternalServerError, "cannot read run usage")
			return
		}
		c.JSON(http.StatusOK, summary)
	}
}

type runUsageQueryRequest struct {
	RunIDs []string `json:"run_ids"`
}

// QueryRunUsage 处理 POST /v1/usage/query，批量聚合当前 API Key 下有记录的 Run。
// 原始数组先去重前校验非空且不超过 100 个，再校验每个 run_id 格式并去重。
func QueryRunUsage(recorder *metering.UsageRecorder) gin.HandlerFunc {
	return func(c *gin.Context) {
		identity, ok := middleware.Identity(c)
		if !ok {
			response.Error(c, http.StatusUnauthorized, "authentication required")
			return
		}
		var req runUsageQueryRequest
		if _, err := decodeJSONBody(c, maxUsageRequestBytes, &req, true); err != nil {
			respondBodyError(c, err)
			return
		}
		if len(req.RunIDs) == 0 {
			response.Error(c, http.StatusBadRequest, "run_ids is required")
			return
		}
		if len(req.RunIDs) > maxUsageQueryRunIDs {
			response.Error(c, http.StatusBadRequest, "run_ids must contain at most 100 entries")
			return
		}
		unique := make([]string, 0, len(req.RunIDs))
		seen := make(map[string]struct{}, len(req.RunIDs))
		for _, runID := range req.RunIDs {
			if !middleware.CallIdentifierPattern.MatchString(runID) {
				response.Error(c, http.StatusBadRequest, "invalid run ID")
				return
			}
			if _, exists := seen[runID]; exists {
				continue
			}
			seen[runID] = struct{}{}
			unique = append(unique, runID)
		}
		runs, err := recorder.ForRuns(c.Request.Context(), identity.APIKeyID, unique)
		if err != nil {
			response.Error(c, http.StatusInternalServerError, "cannot read run usage")
			return
		}
		c.JSON(http.StatusOK, gin.H{"runs": runs})
	}
}
