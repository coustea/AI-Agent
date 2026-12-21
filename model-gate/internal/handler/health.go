// health.go 处理网关健康检查探针请求。
// 探针只确认当前网关进程可处理 HTTP 请求，不访问 Redis、数据库或上游供应商，也不校验凭据；
// 认证、限流与用量记录不在健康检查职责范围内，避免探测放大外部依赖故障。
package handler

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// healthResponse 是健康检查的显式成功响应结构。
type healthResponse struct {
	Status string `json:"status"`
}

// Health 只确认网关可处理请求，不在每次探测时访问 Redis 或供应商。
// 始终返回 200 与 status=ok 的统一信封；用于负载均衡/存活探测，不代表下游依赖可用。
func Health(c *gin.Context) {
	// 不检查下游依赖，避免共享 Redis 或供应商不可用时导致实例被探针批量摘除。
	response.Success(c, http.StatusOK, healthResponse{Status: "ok"})
}
