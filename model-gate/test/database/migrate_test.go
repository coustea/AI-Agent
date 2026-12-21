// migrate_test.go 通过 SQLite 内存库校验 internal/repository/mysql.Migrate 对 ModelGate 自有表 api_keys/usage_records 的建表列、索引与唯一约束契约；
// AutoMigrate 创建缺失的表、列和索引，并可能调整既有列的类型或可空性，但不删除旧库中可能残留的列。
package database_test

import (
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

// TestMigrateCreatesModelGateTablesAndSchema 验证 Migrate 在全新空库上创建 ModelGate 自有表的完整列、
// 索引及 (api_key_id, call_id) 唯一约束语义，并确认不会创建外部 users 表或历史废弃列。
func TestMigrateCreatesModelGateTablesAndSchema(t *testing.T) {
	// 使用进程内 SQLite 共享缓存库验证 GORM 模型标签，避免依赖外部 MySQL；
	// Silent 抑制重复键负向用例的 SQL 日志，TranslateError 与生产配置一致地翻译约束错误。
	db, err := gorm.Open(sqlite.Open("file:migrate_test?mode=memory&cache=shared"), &gorm.Config{
		Logger:         gormlogger.Default.LogMode(gormlogger.Silent),
		TranslateError: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// 用例结束关闭连接池，释放内存库句柄；关闭错误不影响已完成的 schema 断言。
	t.Cleanup(func() { _ = sqlDB.Close() })

	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	// 迁移目标是 ModelGate 自有的 Key 管理与计量表，任一缺失都意味着 TableName 或迁移清单回归。
	if !db.Migrator().HasTable("api_keys") {
		t.Fatal("api_keys table was not created")
	}
	if !db.Migrator().HasTable("usage_records") {
		t.Fatal("usage_records table was not created")
	}
	// 逐列核对 usage_records 的计量、幂等、重放与租约恢复依赖列；字段改名或标签缺失会让运行期 SQL 失败。
	for _, column := range []string{
		"id", "run_id", "call_id", "request_id", "user_id", "api_key_id", "model", "provider",
		"status", "usage_source", "request_hash", "streaming", "cached_tokens",
		"input_tokens", "output_tokens", "total_tokens", "reasoning_tokens",
		"replay_json", "lease_expires_at", "created_at", "updated_at",
	} {
		if !db.Migrator().HasColumn(&model.UsageRecord{}, column) {
			t.Fatalf("missing usage_records column %s", column)
		}
	}
	// 已移除的 project_id 和分散重放响应列不得回流；它们已由用户/Key 作用域和 replay_json 单列替代。
	for _, legacyColumn := range []string{"project_id", "response_status", "response_content_type", "response_headers", "response_body", "replayable"} {
		if db.Migrator().HasColumn(&model.UsageRecord{}, legacyColumn) {
			t.Fatalf("obsolete usage_records column %s must not be created", legacyColumn)
		}
	}
	// 三个索引分别服务过期租约回收（status, lease_expires_at）、按用户聚合 Run（user_id, run_id）
	// 与带 Call-ID 请求幂等去重（api_key_id, call_id），缺失会破坏恢复查询或重复调用防护。
	for _, index := range []string{"idx_usage_lease", "idx_usage_user_run", "uniq_usage_api_key_call"} {
		if !db.Migrator().HasIndex(&model.UsageRecord{}, index) {
			t.Fatalf("usage index %s was not created", index)
		}
	}
	// (api_key_id, call_id) 组合唯一约束只负责数据去重；call_id 为空时允许多条记录。
	callID := "call-1"
	// 构造满足非空列要求的第一条 pending 记录，作为重复键与空 call_id 用例的模板；
	// CallID 使用指针以承载 SQL NULL 语义。
	base := model.UsageRecord{
		RunID: "run-1", CallID: &callID, RequestID: "req-1", UserID: "user-1", APIKeyID: 1,
		Model: "m", Provider: "p", Status: model.UsageStatusPending, CreatedAt: time.Now().UTC(), UpdatedAt: time.Now().UTC(),
	}
	if err := db.Create(&base).Error; err != nil {
		t.Fatal(err)
	}
	duplicate := base
	// 复制模板并清空自增主键、更换 RequestID，把冲突来源限定在 (api_key_id, call_id) 唯一索引上。
	duplicate.ID = 0
	duplicate.RequestID = "req-2"
	// 相同 API Key 与 CallID 的第二次写入必须被唯一约束拒绝，否则重放会重复计量。
	if err := db.Create(&duplicate).Error; err == nil {
		t.Fatal("duplicate (api_key_id, call_id) was not rejected")
	}
	withoutCall := base
	// 清空主键并把 call_id 置为 NULL，验证唯一索引不会把无 Call-ID 的普通调用互相当作重复。
	withoutCall.ID = 0
	withoutCall.CallID = nil
	withoutCall.RequestID = "req-3"
	if err := db.Create(&withoutCall).Error; err != nil {
		t.Fatalf("null call_id rows must not conflict: %v", err)
	}
	// 上一次 Create 会把自增 ID 写回结构体，再次插入前必须清零；第二条 NULL call_id 记录也不能冲突。
	withoutCall.ID = 0
	withoutCall.RequestID = "req-4"
	if err := db.Create(&withoutCall).Error; err != nil {
		t.Fatalf("second null call_id row must not conflict: %v", err)
	}
	// users 属于外部用户系统而非 ModelGate；测试库初始为空，本用例仅确认迁移不会新建该表。
	if db.Migrator().HasTable("users") {
		t.Fatal("migration must not create or touch users table")
	}
	// 逐列核对 api_keys 的标识、摘要、默认 Key 密文、状态、过期与创建时间，缺列会破坏鉴权、撤销或轮换。
	for _, column := range []string{"id", "user_id", "name", "key_prefix", "key_hash", "encrypted_api_key", "status", "expires_at", "created_at"} {
		if !db.Migrator().HasColumn(&model.APIKey{}, column) {
			t.Fatalf("missing api_keys column %s", column)
		}
	}
	// project_id 已从 Key 作用域移除，模型标签不得再生成该废弃列。
	if db.Migrator().HasColumn(&model.APIKey{}, "project_id") {
		t.Fatal("obsolete api_keys column project_id must not be created")
	}
	// 两个索引分别保障按用户/状态过滤查询与 Key 摘要唯一；后者缺失会让同一密钥可被重复登记并削弱鉴权查找。
	for _, index := range []string{"idx_api_keys_user_status", "uniq_api_keys_key_hash"} {
		if !db.Migrator().HasIndex(&model.APIKey{}, index) {
			t.Fatalf("api_keys index %s was not created", index)
		}
	}
}
