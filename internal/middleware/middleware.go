// Package middleware 提供请求日志、异常恢复和 API Key 认证中间件。
package middleware

import (
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
)

const responseInterruptedKey = "response_interrupted"

// Middleware 组合 API Key 服务，供认证中间件复用统一的校验逻辑。
type Middleware struct {
	*service.APIKeyService
	adminKey string
	log      *zap.Logger
}

// New 创建中间件集合；认证使用启动时创建的 API Key 服务，nil 日志器回退为静默日志器。
func New(cfg *config.Config, log *zap.Logger, apiKeys *service.APIKeyService) *Middleware {
	return &Middleware{
		APIKeyService: apiKeys,
		adminKey:      cfg.APIKey.AdminKey,
		log:           logger.Default(log),
	}
}
