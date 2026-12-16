package database

import "time"

const (
	UserStatusActive    int16 = 1
	APIKeyStatusRevoked int16 = 0
	APIKeyStatusActive  int16 = 1
)

// User 只映射网关读取身份所需的 users 字段，表结构由 Mentorly 维护。
type User struct {
	ID       string `gorm:"column:id;type:varchar(36);primaryKey"`
	Username string `gorm:"column:username;type:varchar(100)"`
	Status   int16  `gorm:"column:status;type:smallint"`
}

func (User) TableName() string {
	return "users"
}

type APIKey struct {
	ID        int64      `gorm:"column:id;primaryKey;autoIncrement"`
	UserID    string     `gorm:"column:user_id;type:varchar(36);not null;index;index:idx_api_keys_user_status,priority:1"`
	Name      string     `gorm:"column:name;type:varchar(100);not null"`
	KeyPrefix string     `gorm:"column:key_prefix;type:varchar(20);not null"`
	KeyHash   string     `gorm:"column:key_hash;type:char(64);not null;uniqueIndex"`
	Status    int16      `gorm:"column:status;type:smallint;not null;default:1;index:idx_api_keys_user_status,priority:2"`
	ExpiresAt *time.Time `gorm:"column:expires_at;type:datetime"`
	CreatedAt time.Time  `gorm:"column:created_at;type:datetime;not null"`
}

func (APIKey) TableName() string {
	return "api_keys"
}

// UsageRecord 保存单次模型调用的 Token 计量结果，不记录 Prompt 或输出正文。
type UsageRecord struct {
	ID           int64     `gorm:"column:id;primaryKey;autoIncrement"`
	RequestID    string    `gorm:"column:request_id;type:varchar(64);not null;index"`
	UserID       string    `gorm:"column:user_id;type:varchar(36);not null;index"`
	APIKeyID     int64     `gorm:"column:api_key_id;not null;index"`
	Model        string    `gorm:"column:model;type:varchar(191);not null"`
	Provider     string    `gorm:"column:provider;type:varchar(100);not null"`
	InputTokens  int       `gorm:"column:input_tokens;not null"`
	OutputTokens int       `gorm:"column:output_tokens;not null"`
	TotalTokens  int       `gorm:"column:total_tokens;not null"`
	UsageSource  string    `gorm:"column:usage_source;type:varchar(20);not null"`
	CreatedAt    time.Time `gorm:"column:created_at;type:datetime;not null;index"`
}

func (UsageRecord) TableName() string {
	return "usage_records"
}
