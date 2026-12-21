// usage.go 定义模型调用计量记录的持久化模型、状态常量和聚合结果。
// 调用状态机、租约计时和 Token 不变量由 metering 负责；
// 数据库查询与条件更新由 repository/mysql 负责，本文件只描述数据结构。
package model

import "time"

// Usage 记录状态：pending 表示调用进行中，completed 表示已取得 provider 或 estimated 计量，
// unknown 表示调用已结束但无法获得 Usage，是必须落库的终态。
// 常量字符串直接持久化到 usage_records，并参与条件更新与聚合 SQL 匹配，不能随意改名。
const (
	UsageStatusPending   = "pending"
	UsageStatusCompleted = "completed"
	UsageStatusUnknown   = "unknown"

	UsageSourceProvider  = "provider"
	UsageSourceEstimated = "estimated"
	UsageSourceUnknown   = "unknown"
)

// UsageValues 是单次调用归一化后的 Token 计量事实，供运行时结果与持久化更新复用。
type UsageValues struct {
	InputTokens     int64
	OutputTokens    int64
	TotalTokens     int64
	CachedTokens    int64
	ReasoningTokens int64
	UsageSource     string
}

// ReplayResponse 是可重放成功非流式响应的最小快照。
// 只有满足 Call-ID、非流式、2xx 且正文未超限的响应才会写入数据库；
// 存储为 replay_json 单列，避免普通调用携带大量空响应字段。
type ReplayResponse struct {
	Status      int               `json:"status"`
	ContentType string            `json:"content_type,omitempty"`
	Headers     map[string]string `json:"headers,omitempty"`
	Body        string            `json:"body"`
}

// UsageRecord 保存单次模型调用的计量结果、状态与幂等信息，不记录 Prompt。
// (api_key_id, call_id) 唯一约束用于带 Call-ID 请求的去重；call_id 为空时允许多条记录。
// 查询聚合按 user_id 归属用户全部 Key，key 轮换后历史 Run 仍可读取。
// lease_expires_at 是活跃调用的心跳租约，恢复程序只回收已确认过期的 pending。
type UsageRecord struct {
	ID              int64           `gorm:"column:id;primaryKey;autoIncrement"`
	RunID           string          `gorm:"column:run_id;type:varchar(64);not null;default:'';index:idx_usage_user_run,priority:2"`
	CallID          *string         `gorm:"column:call_id;type:varchar(64);uniqueIndex:uniq_usage_api_key_call,priority:2"`
	RequestID       string          `gorm:"column:request_id;type:varchar(64);not null"`
	UserID          string          `gorm:"column:user_id;type:varchar(191);not null;index:idx_usage_user_run,priority:1"`
	APIKeyID        int64           `gorm:"column:api_key_id;not null;uniqueIndex:uniq_usage_api_key_call,priority:1"`
	Model           string          `gorm:"column:model;type:varchar(191);not null"`
	Provider        string          `gorm:"column:provider;type:varchar(100);not null"`
	Status          string          `gorm:"column:status;type:varchar(16);not null;index:idx_usage_lease,priority:1"`
	UsageSource     string          `gorm:"column:usage_source;type:varchar(20);not null;default:'unknown'"`
	RequestHash     string          `gorm:"column:request_hash;type:char(64);not null;default:''"`
	Streaming       bool            `gorm:"column:streaming;not null;default:false"`
	InputTokens     int64           `gorm:"column:input_tokens;not null;default:0"`
	OutputTokens    int64           `gorm:"column:output_tokens;not null;default:0"`
	TotalTokens     int64           `gorm:"column:total_tokens;not null;default:0"`
	CachedTokens    int64           `gorm:"column:cached_tokens;not null;default:0"`
	ReasoningTokens int64           `gorm:"column:reasoning_tokens;not null;default:0"`
	Replay          *ReplayResponse `gorm:"column:replay_json;type:longtext;serializer:json"`
	LeaseExpiresAt  *time.Time      `gorm:"column:lease_expires_at;type:datetime;index:idx_usage_lease,priority:2"`
	CreatedAt       time.Time       `gorm:"column:created_at;type:datetime;not null"`
	UpdatedAt       time.Time       `gorm:"column:updated_at;type:datetime;not null"`
}

// TableName 固定 Usage 表名，避免 GORM 复数命名规则变化影响 schema。
func (UsageRecord) TableName() string {
	// 表名被迁移、唯一索引与聚合 SQL 直接引用，修改会导致现有 usage_records 表无法命中。
	return "usage_records"
}

// UsageScope 是读写 Usage 时必须同时匹配的用户与 API Key 范围。
type UsageScope struct {
	UserID   string
	APIKeyID int64
}

// CompletionUpdate 是 pending 行转为 completed 时写入的 Token 与可选重放快照。
// UpdatedAt 由仓储统一写入，避免业务层拼接列名或更新时间字段。
type CompletionUpdate struct {
	UsageValues
	Replay    *ReplayResponse
	UpdatedAt time.Time
}

// RunUsageAggregate 是 Run 聚合查询返回的原始列，由 service 转换为公开的 RunUsage。
type RunUsageAggregate struct {
	RunID           string `gorm:"column:run_id"`
	CompletedCalls  int64  `gorm:"column:completed_calls"`
	PendingCalls    int64  `gorm:"column:pending_calls"`
	UnknownCalls    int64  `gorm:"column:unknown_calls"`
	InputTokens     *int64 `gorm:"column:input_tokens"`
	OutputTokens    *int64 `gorm:"column:output_tokens"`
	TotalTokens     *int64 `gorm:"column:total_tokens"`
	CachedTokens    int64  `gorm:"column:cached_tokens"`
	ReasoningTokens int64  `gorm:"column:reasoning_tokens"`
	ProviderCalls   int64  `gorm:"column:provider_calls"`
	EstimatedCalls  int64  `gorm:"column:estimated_calls"`
}

// RunUsage 是单个 Run 的聚合用量。model_calls 统计终态调用
// （completed + unknown），Token 汇总只包含 completed 行；
// unknown 绝不呈现为零消耗。
type RunUsage struct {
	ModelCalls      int64  `json:"model_calls"`
	PendingCalls    int64  `json:"pending_calls"`
	UnknownCalls    int64  `json:"unknown_calls"`
	InputTokens     *int64 `json:"input_tokens"`
	OutputTokens    *int64 `json:"output_tokens"`
	TotalTokens     *int64 `json:"total_tokens"`
	CachedTokens    int64  `json:"cached_tokens"`
	ReasoningTokens int64  `json:"reasoning_tokens"`
	Complete        bool   `json:"complete"`
	UsageSource     string `json:"usage_source"`
}
