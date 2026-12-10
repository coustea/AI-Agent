// health.go 处理网关健康检查探针请求。

package handler

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// Health 只确认网关可处理请求，不在每次探测时访问 Redis 或供应商。
func Health(c *gin.Context) {
	response.Success(c, http.StatusOK, gin.H{"status": "ok"})
}
