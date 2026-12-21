// mysql.go 创建 MySQL 连接池，并迁移 ModelGate 自有的 api_keys 与 usage_records 表。
// 所有 GORM 连接配置、错误翻译和迁移入口集中在 repository/mysql。
package mysql

import (
	"net"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/model"
	drivermysql "github.com/go-sql-driver/mysql"
	"go.uber.org/zap"
	gormmysql "gorm.io/driver/mysql"
	"gorm.io/gorm"
)

// NewMysql 按配置建立 MySQL 连接池。
// config 必须已加载且 DatabaseConfig.Mysql 完整；logger 必须非空，用于输出非敏感连接诊断。
// 失败返回 nil 与错误；成功时调用方需通过 db.DB() 获取底层 *sql.DB 并负责关闭。
func NewMysql(config *config.Config, logger *zap.Logger) (*gorm.DB, error) {
	cfg := config.DatabaseConfig.Mysql

	// 使用驱动配置对象并通过 FormatDSN 生成连接串，避免手工拼接遗漏或写错连接参数。
	driverConfig := drivermysql.NewConfig()
	driverConfig.User = cfg.Username
	driverConfig.Passwd = cfg.Password
	driverConfig.Net = "tcp"
	// JoinHostPort 正确格式化 host:port 并兼容 IPv6 地址，端口由 int 转为十进制字符串。
	driverConfig.Addr = net.JoinHostPort(cfg.Host, strconv.Itoa(cfg.Port))
	driverConfig.DBName = cfg.Database
	// ParseTime 让 DATETIME 扫描为 time.Time；统一以 UTC 解析，避免租约、过期判断在不同时区实例间漂移。
	driverConfig.ParseTime = true
	driverConfig.Loc = time.UTC
	// 连接字符集统一为 utf8mb4，确保客户端与服务端按同一编码解释多字节字符，避免乱码。
	driverConfig.Params = map[string]string{"charset": "utf8mb4"}
	// FormatDSN 将结构与参数格式化为驱动 DSN；该值只传给 gormmysql.Open，不写入日志。
	dsn := driverConfig.FormatDSN()

	// TranslateError 让唯一约束错误可通过 gorm.ErrDuplicatedKey 判定，仓储据此
	// 区分幂等冲突与数据库连接/事务故障；混淆二者会导致重复调用上游。
	db, err := gorm.Open(gormmysql.Open(dsn), &gorm.Config{TranslateError: true})
	if err != nil {
		// 启动阶段连接失败直接记录并返回错误，由上层终止初始化，不返回半初始化句柄。
		logger.Error("mysql connection failed", zap.Error(err))
		return nil, err
	}

	// 取出底层 *sql.DB 以设置连接池参数；GORM 不直接暴露这些池配置入口。
	sqlDB, err := db.DB()
	if err != nil {
		logger.Error("failed to get mysql connection pool", zap.Error(err))
		return nil, err
	}

	// 最大打开与空闲连接数来自配置，限制并发连接峰值并保留可复用连接。
	sqlDB.SetMaxOpenConns(cfg.MaxOpenConns)
	sqlDB.SetMaxIdleConns(cfg.MaxIdleConns)
	// 配置以秒为单位，转换为 time.Duration 防止被误当纳秒；分别限制连接总寿命与空闲寿命。
	sqlDB.SetConnMaxLifetime(time.Duration(cfg.ConnMaxLifetime) * time.Second)
	sqlDB.SetConnMaxIdleTime(time.Duration(cfg.ConnMaxIdleTime) * time.Second)

	// 仅输出地址、库名与池大小等非敏感元数据，不在日志中暴露数据库凭据。
	logger.Info("mysql connected successfully",
		zap.String("host", cfg.Host),
		zap.Int("port", cfg.Port),
		zap.String("database", cfg.Database),
		zap.Int("max_open_conns", cfg.MaxOpenConns),
		zap.Int("max_idle_conns", cfg.MaxIdleConns),
	)

	// 返回共享连接池句柄，其生命周期由调用方管理。
	return db, nil
}

// Migrate 只对 ModelGate 自有表执行 AutoMigrate：创建缺失的表、列和索引，
// 并对已有列按 model 定义调整类型、长度、可空性与默认值；不删除旧列，也不做数据回填。
// 开发阶段 schema 变更直接修改 model 层结构并重建开发库，不保留兼容回填逻辑。
// 返回底层迁移错误，本函数不重试也不做数据回填。
func Migrate(db *gorm.DB) error {
	// 只迁移 api_keys 与 usage_records；users 表属于 Mentorly 的外部数据，绝不能纳入 AutoMigrate。
	// 启动时同步表结构（含已有列的自动调整），失败会由调用方终止启动；破坏性 schema 变更仍需按约定重建开发库，本函数不做数据回填。
	return db.AutoMigrate(&model.APIKey{}, &model.UsageRecord{})
}
