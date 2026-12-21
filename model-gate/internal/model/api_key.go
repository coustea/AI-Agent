// api_key.go 定义 API Key 的数据模型与状态常量。
// 该结构同时作为 GORM 表结构模型；数据库操作由 repository/mysql 负责，
// 本文件只描述数据结构与约束语义。
package model

import "time"

// API Key 状态：revoked 表示记录已被撤销（用户主动撤销或默认 Key 损坏后的重签清理），
// 两种撤销来源均不可再用于 /v1/* 鉴权；active 仅表示未撤销，实际可用还需未过期且所属用户启用。
// 状态值直接持久化到 api_keys.status，必须保持 0/1 稳定，不能重排。
const (
	APIKeyStatusRevoked int16 = 0
	APIKeyStatusActive  int16 = 1
)

// APIKey 是 ModelGate 自有的 API Key 记录：普通 Key 只保存摘要与前缀，明文仅在创建时返回一次；
// 默认 Key 额外保存加密明文供网关复用，响应与列表绝不返回密文。user_id 为不透明作用域字段，
// 不建立指向外部系统用户表的外键。
type APIKey struct {
	ID              int64      `gorm:"column:id;primaryKey;autoIncrement"`
	UserID          string     `gorm:"column:user_id;type:varchar(191);not null;index:idx_api_keys_user_status,priority:1"`
	Name            string     `gorm:"column:name;type:varchar(100);not null"`
	KeyPrefix       string     `gorm:"column:key_prefix;type:varchar(20);not null"`
	KeyHash         string     `gorm:"column:key_hash;type:char(64);not null;uniqueIndex:uniq_api_keys_key_hash"`
	EncryptedAPIKey *string    `gorm:"column:encrypted_api_key;type:text"`
	Status          int16      `gorm:"column:status;type:smallint;not null;default:1;index:idx_api_keys_user_status,priority:2"`
	ExpiresAt       *time.Time `gorm:"column:expires_at;type:datetime"`
	CreatedAt       time.Time  `gorm:"column:created_at;type:datetime;not null"`
}

// TableName 固定 API Key 表名，避免 GORM 复数命名规则变化影响 schema。
func (APIKey) TableName() string {
	// 表名与迁移、唯一索引及鉴权子查询中的 api_keys 引用保持一致，改名会导致旧表不可见。
	return "api_keys"
}
