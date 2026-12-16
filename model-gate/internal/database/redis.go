// Package database 负责初始化网关使用的数据库客户端；当前提供 Redis 连接池和启动检查。
package database

import (
	"context"
	"fmt"
	"net"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

// NewRedisClient 根据统一配置创建 Redis 客户端，并执行带截止时间的连通性检查。
// 检查失败时关闭客户端并返回错误，成功后记录连接信息并由调用方负责关闭客户端。
func NewRedisClient(cfg *config.Config, baseLog *zap.Logger) (*redis.Client, error) {
	log := logger.Default(baseLog)
	redisCfg := cfg.Redis
	addr := net.JoinHostPort(redisCfg.Host, strconv.Itoa(redisCfg.Port))
	// 创建可复用的 Redis 客户端和连接池，实际连通性由后面的 PING 验证。
	rdb := redis.NewClient(&redis.Options{
		Addr:     addr,
		DB:       redisCfg.DB,
		PoolSize: redisCfg.PoolSize,
		// 让命令的网络读写遵循传入 Context 的截止时间。
		ContextTimeoutEnabled: true,
	})

	// 为启动检查设置 5 秒截止时间，避免等待 Redis 时无限阻塞启动流程。
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	// 主动执行命令，检查网络连接以及所选数据库是否可用。
	if err := rdb.Ping(ctx).Err(); err != nil {
		// 初始化失败时由构造函数清理连接池，调用方只会收到 nil 和错误。
		_ = rdb.Close()
		return nil, fmt.Errorf("ping redis: %w", err)
	}

	log.Info(
		"redis client initialized",
		zap.String("addr", addr),
		zap.Int("db", redisCfg.DB),
		zap.Int("pool_size", redisCfg.PoolSize),
	)
	return rdb, nil
}
