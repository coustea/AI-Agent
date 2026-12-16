package database

import "gorm.io/gorm"

// Migrate 只迁移 ModelGate 自有的 api_keys 与 usage_records 表，users 表由 Mentorly 维护。
func Migrate(db *gorm.DB) error {
	return db.AutoMigrate(&APIKey{}, &UsageRecord{})
}
