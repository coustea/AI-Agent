// cors.go 定义浏览器跨域调用网关时允许的方法和请求头。
package middleware

import (
	"net/http"

	"github.com/gin-contrib/cors"
	"github.com/gin-gonic/gin"
)

// CORS 允许任意来源的前端使用 Bearer 凭据，不启用跨域 Cookie。
func CORS() gin.HandlerFunc {
	cfg := cors.DefaultConfig()
	cfg.AllowAllOrigins = true
	cfg.AllowMethods = []string{http.MethodGet, http.MethodPost, http.MethodOptions}

	// 默认已允许 Content-Type，额外放行网关认证和选择供应商所需的请求头。
	cfg.AddAllowHeaders("Authorization", "X-Provider")

	// 允许浏览器读取请求 ID 和限流后的重试时间。
	cfg.ExposeHeaders = []string{"X-Request-ID", "Retry-After"}
	return cors.New(cfg)
}
