// callid.go 校验并回显调用关联头，保证成功、限流与错误响应都能关联到客户端请求。
package middleware

import (
	"net/http"
	"regexp"

	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// CallIdentifierPattern 校验 X-Run-ID、X-Call-ID 与 usage 查询 run_id 的格式。
var CallIdentifierPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// CallHeaders 在模型请求进入限流前校验 X-Run-ID / X-Call-ID 并回显到响应头。
// 非法格式直接返回 400，且不回显非法值。
func CallHeaders() gin.HandlerFunc {
	return func(c *gin.Context) {
		runID := c.GetHeader("X-Run-ID")
		if runID != "" {
			if !CallIdentifierPattern.MatchString(runID) {
				c.Abort()
				response.Error(c, http.StatusBadRequest, "invalid run ID")
				return
			}
			c.Header("X-Run-ID", runID)
		}
		callID := c.GetHeader("X-Call-ID")
		if callID != "" {
			if !CallIdentifierPattern.MatchString(callID) {
				c.Abort()
				response.Error(c, http.StatusBadRequest, "invalid call ID")
				return
			}
			c.Header("X-Call-ID", callID)
		}
		c.Next()
	}
}
