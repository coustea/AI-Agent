package database_test

import (
	"testing"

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
		"id", "request_id", "user_id", "api_key_id", "model", "provider",
		"input_tokens", "output_tokens", "total_tokens", "usage_source", "created_at",
	} {
		if !db.Migrator().HasColumn(&database.UsageRecord{}, column) {
			t.Fatalf("missing usage_records column %s", column)
		}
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
