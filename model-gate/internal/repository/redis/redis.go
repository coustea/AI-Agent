// redis.go 创建网关使用的 Redis 客户端，并执行启动时的连通性检查。
package redis

import (
	"context"
	"fmt"
	"net"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	goredis "github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

// NewRedisClient 根据统一配置创建 Redis 客户端，并执行带截止时间的连通性检查。
// 检查失败时关闭客户端并返回错误，成功后由调用方负责关闭客户端。
// cfg 必须提供已加载的 Redis 配置；baseLog 作为日志父级，为 nil 时回退 no-op 日志器。
func NewRedisClient(cfg *config.Config, baseLog *zap.Logger) (*goredis.Client, error) {
	// logger.Default 将 nil 父日志替换为 no-op 日志器，避免启动测试传 nil 时调用日志方法 panic。
	log := logger.Default(baseLog)
	// 读取已校验的 Redis 配置；地址、DB 与池大小直接映射到客户端选项。
	redisCfg := cfg.Database.Redis
	// JoinHostPort 正确拼接 IPv6 主机的方括号与端口，端口由 int 转为十进制字符串。
	addr := net.JoinHostPort(redisCfg.Host, strconv.Itoa(redisCfg.Port))
	// 创建可复用的 Redis 客户端和连接池，实际连通性由后面的 PING 验证。
	rdb := goredis.NewClient(&goredis.Options{
		Addr:     addr,
		DB:       redisCfg.DB,
		PoolSize: redisCfg.PoolSize,
		// 让命令的网络读写遵循传入 Context 的截止时间。
		ContextTimeoutEnabled: true,
	})

	// 为启动检查设置 5 秒截止时间，避免等待 Redis 时无限阻塞启动流程。
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	// 成功或失败路径都释放定时器资源；检查用独立 Background，因为启动阶段尚无请求上下文。
	defer cancel()
	// PING 验证网络连通与认证；失败必须在返回前清理连接池，不交出半初始化客户端。
	if err := rdb.Ping(ctx).Err(); err != nil {
		// 初始化失败时由构造函数清理连接池，调用方只会收到 nil 和错误。
		// Close 失败不能覆盖原始 Ping 原因，因此忽略其返回值。
		_ = rdb.Close()
		return nil, fmt.Errorf("ping redis: %w", err)
	}

	// 仅记录地址、DB 与池大小等非敏感信息，不输出密码或连接串。
	log.Info(
		"redis client initialized",
		zap.String("addr", addr),
		zap.Int("db", redisCfg.DB),
		zap.Int("pool_size", redisCfg.PoolSize),
	)
	// 返回的客户端生命周期归调用方管理，调用方需在退出时 Close。
	return rdb, nil
}
