// mysql.go 创建 MySQL 连接池，并执行仅限 ModelGate 自有表的迁移与历史空值回填。

package database

import (
	"fmt"
	"net"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/go-sql-driver/mysql"
	"go.uber.org/zap"
	gormMysql "gorm.io/driver/mysql"
	"gorm.io/gorm"
)

func NewMysql(config *config.Config, logger *zap.Logger) (*gorm.DB, error) {
	cfg := config.DatabaseConfig.Mysql

	driverConfig := mysql.NewConfig()
	driverConfig.User = cfg.Username
	driverConfig.Passwd = cfg.Password
	driverConfig.Net = "tcp"
	driverConfig.Addr = net.JoinHostPort(cfg.Host, strconv.Itoa(cfg.Port))
	driverConfig.DBName = cfg.Database
	driverConfig.ParseTime = true
	driverConfig.Loc = time.UTC
	driverConfig.Params = map[string]string{"charset": "utf8mb4"}
	dsn := driverConfig.FormatDSN()

	// TranslateError 让唯一约束错误可通过 gorm.ErrDuplicatedKey 判定，Metering
	// 据此区分幂等冲突与数据库连接/事务故障；混淆二者会导致重复调用上游。
	db, err := gorm.Open(gormMysql.Open(dsn), &gorm.Config{TranslateError: true})
	if err != nil {
		logger.Error("mysql connection failed", zap.Error(err))
		return nil, err
	}

	sqlDB, err := db.DB()
	if err != nil {
		logger.Error("failed to get mysql connection pool", zap.Error(err))
		return nil, err
	}

	// 配置连接池
	sqlDB.SetMaxOpenConns(cfg.MaxOpenConns)
	sqlDB.SetMaxIdleConns(cfg.MaxIdleConns)
	sqlDB.SetConnMaxLifetime(time.Duration(cfg.ConnMaxLifetime) * time.Second)
	sqlDB.SetConnMaxIdleTime(time.Duration(cfg.ConnMaxIdleTime) * time.Second)

	logger.Info("mysql connected successfully",
		zap.String("host", cfg.Host),
		zap.Int("port", cfg.Port),
		zap.String("database", cfg.Database),
		zap.Int("max_open_conns", cfg.MaxOpenConns),
		zap.Int("max_idle_conns", cfg.MaxIdleConns),
	)

	return db, nil
}

// Migrate applies GORM AutoMigrate only to ModelGate's own tables in its own
// database. AutoMigrate creates missing tables/columns/indexes and may widen or
// adjust column types to the Go model; it does not drop obsolete columns/tables
// and does not rewrite old data. Destructive schema changes still need an
// explicit operator-reviewed migration. New nullable columns are safe for old
// rows; old completed rows without replayable=true must not be replayed.
func Migrate(db *gorm.DB) error {
	if err := db.AutoMigrate(&APIKey{}, &UsageRecord{}); err != nil {
		return err
	}
	// 旧版本可能写入 NULL；Go 模型使用字符串字段，MySQL 扫描 NULL 会失败。
	// 只回填空值，不改 Token、状态、时间或响应正文，保证升级后的历史记录可读。
	for _, statement := range []string{
		"UPDATE usage_records SET response_headers = '' WHERE response_headers IS NULL",
		"UPDATE usage_records SET response_body = '' WHERE response_body IS NULL",
		"UPDATE usage_records SET updated_at = created_at WHERE updated_at IS NULL",
	} {
		if err := db.Exec(statement).Error; err != nil {
			return fmt.Errorf("backfill usage_records after AutoMigrate: %w", err)
		}
	}
	return nil
}
