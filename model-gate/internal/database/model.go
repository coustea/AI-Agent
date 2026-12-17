// model.go 定义 ModelGate 自有数据库的两张表及其约束语义。
// api_keys 只保存摘要；usage_records 保存完整计量生命周期、租约、重放与聚合依据。

package database

import "time"

// APIKey 与 UsageRecord 是 ModelGate 独立数据库 modelgate 的全部表；user_id 是外部身份系统
// 传入的不透明标识，网关只按它做归属隔离与限流，不映射或查询任何外部用户表。

// API Key 状态：revoked 表示用户主动撤销，active 表示仍可用于 /v1/* 调用。
const (
	APIKeyStatusRevoked int16 = 0
	APIKeyStatusActive  int16 = 1
)

// APIKey 是 ModelGate 自有的 API Key 记录，只保存摘要与前缀，明文仅在创建时返回一次。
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

// Usage 记录状态：pending 表示调用进行中，completed 表示已取得 provider 或 estimated 计量，
// unknown 表示调用已结束但无法获得 Usage，是必须落库的终态。
const (
	UsageStatusPending   = "pending"
	UsageStatusCompleted = "completed"
	UsageStatusUnknown   = "unknown"

	UsageSourceProvider  = "provider"
	UsageSourceEstimated = "estimated"
	UsageSourceUnknown   = "unknown"
)

// UsageRecord 保存单次模型调用的计量结果、状态与幂等信息，不记录 Prompt；
// 只有带 Call-ID 且体积受限的成功非流式响应才保存重放正文。
// (api_key_id, call_id) 唯一约束用于数据去重，请求幂等由调用前登记 pending 与请求指纹共同完成。
// lease_expires_at 是活跃调用的心跳租约（不是按 created_at 推断过期），恢复程序只回收
// 已确认过期的 pending；updated_at 记录最后一次状态或心跳更新时间。
type UsageRecord struct {
	ID                  int64      `gorm:"column:id;primaryKey;autoIncrement"`
	RunID               string     `gorm:"column:run_id;type:varchar(64);not null;default:'';index:idx_usage_run,priority:2"`
	CallID              *string    `gorm:"column:call_id;type:varchar(64);uniqueIndex:idx_usage_key_call,priority:2"`
	RequestID           string     `gorm:"column:request_id;type:varchar(64);not null;index"`
	UserID              string     `gorm:"column:user_id;type:varchar(36);not null;index"`
	APIKeyID            int64      `gorm:"column:api_key_id;not null;index;index:idx_usage_run,priority:1;uniqueIndex:idx_usage_key_call,priority:1"`
	Model               string     `gorm:"column:model;type:varchar(191);not null"`
	Provider            string     `gorm:"column:provider;type:varchar(100);not null"`
	Status              string     `gorm:"column:status;type:varchar(16);not null;index;index:idx_usage_lease,priority:1"`
	UsageSource         string     `gorm:"column:usage_source;type:varchar(20);not null;default:'unknown'"`
	RequestHash         string     `gorm:"column:request_hash;type:char(64);not null;default:''"`
	Streaming           bool       `gorm:"column:streaming;not null;default:false"`
	InputTokens         int64      `gorm:"column:input_tokens;not null;default:0"`
	OutputTokens        int64      `gorm:"column:output_tokens;not null;default:0"`
	TotalTokens         int64      `gorm:"column:total_tokens;not null;default:0"`
	CachedTokens        int64      `gorm:"column:cached_tokens;not null;default:0"`
	ReasoningTokens     int64      `gorm:"column:reasoning_tokens;not null;default:0"`
	ResponseStatus      int        `gorm:"column:response_status;not null;default:0"`
	ResponseContentType string     `gorm:"column:response_content_type;type:varchar(255);not null;default:''"`
	ResponseHeaders     string     `gorm:"column:response_headers;type:text"`
	ResponseBody        string     `gorm:"column:response_body;type:longtext"`
	Replayable          bool       `gorm:"column:replayable;not null;default:false"`
	LeaseExpiresAt      *time.Time `gorm:"column:lease_expires_at;type:datetime;index:idx_usage_lease,priority:2"`
	CreatedAt           time.Time  `gorm:"column:created_at;type:datetime;not null;index"`
	UpdatedAt           *time.Time `gorm:"column:updated_at;type:datetime"`
}

func (UsageRecord) TableName() string {
	return "usage_records"
}
