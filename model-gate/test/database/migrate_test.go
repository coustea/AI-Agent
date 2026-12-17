package database_test

import (
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"

	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

func TestMigrateCreatesOnlyAPIKeys(t *testing.T) {
	db, err := gorm.Open(sqlite.Open("file:migrate_test?mode=memory&cache=shared"), &gorm.Config{
		Logger: gormlogger.Default.LogMode(gormlogger.Silent),
	})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sqlDB.Close() })

	if err := database.Migrate(db); err != nil {
		t.Fatal(err)
	}
	if !db.Migrator().HasTable("api_keys") {
		t.Fatal("api_keys table was not created")
	}
	if !db.Migrator().HasTable("usage_records") {
		t.Fatal("usage_records table was not created")
	}
	for _, column := range []string{
		"id", "run_id", "call_id", "request_id", "user_id", "api_key_id", "model", "provider",
		"status", "usage_source", "request_hash", "streaming", "cached_tokens",
		"input_tokens", "output_tokens", "total_tokens", "reasoning_tokens",
		"response_status", "response_content_type", "response_body", "created_at",
		"response_headers", "replayable", "lease_expires_at", "updated_at",
	} {
		if !db.Migrator().HasColumn(&database.UsageRecord{}, column) {
			t.Fatalf("missing usage_records column %s", column)
		}
	}
	if !db.Migrator().HasIndex(&database.UsageRecord{}, "idx_usage_lease") {
		t.Fatal("usage lease index was not created")
	}
	// (api_key_id, call_id) 组合唯一约束只负责数据去重；call_id 为空时允许多条记录。
	callID := "call-1"
	base := database.UsageRecord{
		RunID: "run-1", CallID: &callID, RequestID: "req-1", UserID: "user-1", APIKeyID: 1,
		Model: "m", Provider: "p", Status: database.UsageStatusPending, CreatedAt: time.Now().UTC(),
	}
	if err := db.Create(&base).Error; err != nil {
		t.Fatal(err)
	}
	duplicate := base
	duplicate.ID = 0
	duplicate.RequestID = "req-2"
	if err := db.Create(&duplicate).Error; err == nil {
		t.Fatal("duplicate (api_key_id, call_id) was not rejected")
	}
	withoutCall := base
	withoutCall.ID = 0
	withoutCall.CallID = nil
	withoutCall.RequestID = "req-3"
	if err := db.Create(&withoutCall).Error; err != nil {
		t.Fatalf("null call_id rows must not conflict: %v", err)
	}
	withoutCall.ID = 0
	withoutCall.RequestID = "req-4"
	if err := db.Create(&withoutCall).Error; err != nil {
		t.Fatalf("second null call_id row must not conflict: %v", err)
	}
	if db.Migrator().HasTable("users") {
		t.Fatal("migration must not create or touch users table")
	}
	for _, column := range []string{"id", "user_id", "name", "key_prefix", "key_hash", "status", "expires_at", "created_at"} {
		if !db.Migrator().HasColumn(&database.APIKey{}, column) {
			t.Fatalf("missing api_keys column %s", column)
		}
	}
}

// legacyUsageRecord mirrors the pre-refactor table. AutoMigrate must add the
// new nullable/defaulted columns without deleting or rewriting existing rows.
type legacyUsageRecord struct {
	ID                  int64     `gorm:"column:id;primaryKey;autoIncrement"`
	RunID               string    `gorm:"column:run_id;type:varchar(64);not null;default:'';index:idx_usage_run,priority:2"`
	CallID              *string   `gorm:"column:call_id;type:varchar(64);uniqueIndex:idx_usage_key_call,priority:2"`
	RequestID           string    `gorm:"column:request_id;type:varchar(64);not null;index"`
	UserID              string    `gorm:"column:user_id;type:varchar(36);not null;index"`
	APIKeyID            int64     `gorm:"column:api_key_id;not null;index;index:idx_usage_run,priority:1;uniqueIndex:idx_usage_key_call,priority:1"`
	Model               string    `gorm:"column:model;type:varchar(191);not null"`
	Provider            string    `gorm:"column:provider;type:varchar(100);not null"`
	Status              string    `gorm:"column:status;type:varchar(16);not null;index"`
	UsageSource         string    `gorm:"column:usage_source;type:varchar(20);not null;default:'unknown'"`
	RequestHash         string    `gorm:"column:request_hash;type:char(64);not null;default:''"`
	Streaming           bool      `gorm:"column:streaming;not null;default:false"`
	InputTokens         int64     `gorm:"column:input_tokens;not null;default:0"`
	OutputTokens        int64     `gorm:"column:output_tokens;not null;default:0"`
	TotalTokens         int64     `gorm:"column:total_tokens;not null;default:0"`
	CachedTokens        int64     `gorm:"column:cached_tokens;not null;default:0"`
	ResponseStatus      int       `gorm:"column:response_status;not null;default:0"`
	ResponseContentType string    `gorm:"column:response_content_type;type:varchar(255);not null;default:''"`
	ResponseBody        string    `gorm:"column:response_body;type:longtext"`
	CreatedAt           time.Time `gorm:"column:created_at;type:datetime;not null;index"`
}

func (legacyUsageRecord) TableName() string { return "usage_records" }

func TestMigrateUpgradesLegacyUsageTableWithoutLosingRows(t *testing.T) {
	db, err := gorm.Open(sqlite.Open("file:migrate_legacy_test?mode=memory&cache=shared"), &gorm.Config{
		Logger: gormlogger.Default.LogMode(gormlogger.Silent),
	})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := db.AutoMigrate(&legacyUsageRecord{}); err != nil {
		t.Fatal(err)
	}
	callID := "legacy-call"
	legacy := legacyUsageRecord{
		RunID: "legacy-run", CallID: &callID, RequestID: "legacy-req", UserID: "u", APIKeyID: 1,
		Model: "m", Provider: "p", Status: database.UsageStatusCompleted, UsageSource: database.UsageSourceProvider,
		InputTokens: 7, OutputTokens: 3, TotalTokens: 10, ResponseStatus: 200,
		ResponseContentType: "application/json", ResponseBody: `{"old":true}`, CreatedAt: time.Now().UTC(),
	}
	if err := db.Create(&legacy).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Migrate(db); err != nil {
		t.Fatalf("upgrade migration failed: %v", err)
	}
	if err := database.Migrate(db); err != nil {
		t.Fatalf("migration should be idempotent: %v", err)
	}
	var upgraded database.UsageRecord
	if err := db.Where("call_id = ?", callID).First(&upgraded).Error; err != nil {
		t.Fatalf("legacy row disappeared during migration: %v", err)
	}
	if upgraded.Status != database.UsageStatusCompleted || upgraded.InputTokens != 7 || upgraded.OutputTokens != 3 ||
		upgraded.TotalTokens != 10 || upgraded.ResponseBody != `{"old":true}` {
		t.Fatalf("legacy data changed during upgrade: %+v", upgraded)
	}
	if upgraded.Replayable {
		t.Fatal("legacy response without an explicit replayable marker must not be treated as replayable")
	}
}
