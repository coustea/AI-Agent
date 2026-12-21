// apikey.go 实现用户级 API Key 的创建、查询、撤销、校验与默认 Key 加解密业务，明文不落库。
// 所有持久化通过 repository.APIKeyRepository 完成；默认 Key 的 AES-256-GCM 加解密、
// AAD 归属绑定与事务内复用策略由 APIKeyService 自己负责，仓储只读写密文字段。
package service

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"go.uber.org/zap"
)

const (
	// apiKeyPrefix 是公开凭据的固定前缀，仅用于识别格式与展示，不参与鉴权。
	apiKeyPrefix = "mg_"
	// apiKeyRandomBytes 提供 256 位随机熵，编码后构成凭据的不可预测主体。
	apiKeyRandomBytes = 32
	// apiKeyPrefixRandomLen 是展示前缀保留的随机字符数，避免所有 Key 只看得到固定前缀。
	apiKeyPrefixRandomLen = 8
	// maxAPIKeyNameRunes 与 api_keys.name 的 varchar(100) 字符宽度保持一致。
	maxAPIKeyNameRunes = 100
	// maxAPIKeyExpiresIn 保证秒数转换为 time.Duration 后不会溢出。
	maxAPIKeyExpiresIn = math.MaxInt64 / int64(time.Second)
	// minEncryptionKeyBytes 防止过短的环境密钥被静默派生为可预测的固定 AES 密钥。
	minEncryptionKeyBytes = 32
)

var (
	// ErrInvalidAPIKey 表示 API Key 不存在、已撤销、已过期或所属账号已停用。
	ErrInvalidAPIKey = errors.New("invalid api key")
	// ErrAPIKeyNotFound 表示当前用户范围内没有对应的 API Key 记录。
	ErrAPIKeyNotFound = errors.New("api key not found")
	// ErrInvalidAPIKeyName 表示名称去空白后为空或超过数据库列宽。
	ErrInvalidAPIKeyName = errors.New("api key name must be 1-100 characters")
	// ErrInvalidAPIKeyExpiresIn 表示有效期小于 0 或超出安全换算范围。
	ErrInvalidAPIKeyExpiresIn = errors.New("expires_in must be 0 or a positive duration within range")
)

// Identity 是认证后写入请求上下文的可信身份，调用方不得用客户端输入覆盖。
// UserID 是不透明用户标识；API Key 鉴权会填充正数 APIKeyID 供计量与幂等作用域使用，
// JWT 鉴权只填充 UserID，APIKeyID 保持零值。
type Identity struct {
	UserID   string
	APIKeyID int64
}

// APIKeyService 负责 API Key 业务规则、默认 Key 加解密，以 repository 作为唯一持久化数据源。
// 服务构造后不持有可变状态，方法可并发调用；并发一致性（行锁与事务）由仓储接口承担。
type APIKeyService struct {
	store repository.APIKeyRepository
	aead  cipher.AEAD
	log   *zap.Logger
}

// NewAPIKeyService 校验默认 Key 加密密钥并初始化 AEAD，构造 API Key 业务服务。
// encryptionSecret 会先去除首尾空白，长度不足 minEncryptionKeyBytes 时拒绝启动；
// 通过 SHA-256 派生 32 字节 AES 密钥并创建随机 nonce 的 AES-256-GCM。
// 调用方必须保证 store 非 nil；错误仅来自密钥校验或密码器初始化，baseLog 由 logger.Default 归一。
func NewAPIKeyService(store repository.APIKeyRepository, encryptionSecret string, baseLog *zap.Logger) (*APIKeyService, error) {
	// 先去除首尾空白，避免环境变量尾换行计入长度或改变派生密钥。
	secret := strings.TrimSpace(encryptionSecret)
	// 长度下限阻止过短密钥被派生为低熵 AES 密钥，配置错误在启动时失败而不是静默运行。
	if len(secret) < minEncryptionKeyBytes {
		return nil, fmt.Errorf("api key encryption key must be at least %d bytes", minEncryptionKeyBytes)
	}
	// 固定派生 32 字节密钥以匹配 AES-256；相同 secret 必须稳定映射，否则已存默认 Key 密文会全部无法解密。
	digest := sha256.Sum256([]byte(secret))
	block, err := aes.NewCipher(digest[:])
	if err != nil {
		return nil, fmt.Errorf("initialize api key cipher: %w", err)
	}
	// 随机 nonce 由 Seal 自动生成并写入密文，避免调用方错误复用 nonce 破坏 GCM 安全性。
	aead, err := cipher.NewGCMWithRandomNonce(block)
	if err != nil {
		return nil, fmt.Errorf("initialize api key cipher: %w", err)
	}
	// 日志器归一后附加 service 标记，服务内所有审计日志共享同一服务标识。
	return &APIKeyService{
		store: store,
		aead:  aead,
		log:   logger.Default(baseLog).With(zap.String("service", "api_key")),
	}, nil
}

// sealDefaultKey 加密默认 Key 明文并返回可持久化的 "v1:" 密文。
// AAD 绑定所属用户与记录 ID，使密文复制到其他用户或记录时无法通过 Open；
// 随机 nonce 由 AEAD 自动生成并包含在输出中。owner 必须与记录一致，id 必须已由持久化回填。
func (s *APIKeyService) sealDefaultKey(plain, owner string, id int64) string {
	// nonce 传 nil 表示由随机 nonce AEAD 生成并写入密文；附加数据校验归属，篡改或挪用会导致解密失败。
	sealed := s.aead.Seal(nil, nil, []byte(plain), defaultKeyAAD(owner, id))
	// 版本前缀为密文格式演进保留，open 只接受 v1；URL 安全 base64 避免文本存储转义问题。
	return "v1:" + base64.URLEncoding.EncodeToString(sealed)
}

// openDefaultKey 解密当前用户的默认 Key 密文并校验内容摘要，成功返回明文与 true。
// row 为空、缺少 ID/密文、版本前缀不匹配、base64 解码失败、密文过短、AAD/密钥错误
// 或解密结果与 row.KeyHash 不符时均返回 ("", false)，由调用方决定重签策略；
// 不记录日志、不修改记录。调用方必须传入与该行一致的用户范围 owner。
func (s *APIKeyService) openDefaultKey(row *model.APIKey, owner string) (string, bool) {
	// 缺少必需字段的记录不可复用；nil 行防御避免解引用崩溃。
	if row == nil || row.ID == 0 || row.EncryptedAPIKey == nil {
		return "", false
	}
	// 只接受当前版本前缀，未知格式不尝试兼容，交给调用方撤销并重签。
	encoded, ok := strings.CutPrefix(*row.EncryptedAPIKey, "v1:")
	if !ok {
		return "", false
	}
	// 解码失败或长度不足 AEAD 开销说明密文损坏，提前拒绝避免无意义的 Open 计算。
	sealed, err := base64.URLEncoding.DecodeString(encoded)
	if err != nil || len(sealed) < s.aead.Overhead() {
		return "", false
	}
	// Open 同时验证 AAD 中的 owner 与 row.ID，跨用户或跨记录复制密文会在此失败。
	recovered, err := s.aead.Open(nil, nil, sealed, defaultKeyAAD(owner, row.ID))
	if err != nil {
		return "", false
	}
	// 解密成功仍要核对摘要，防止篡改 key_hash 或密文与摘要错配后把非预期凭据返回调用方。
	if hashAPIKey(string(recovered)) != row.KeyHash {
		return "", false
	}
	return string(recovered), true
}

// defaultKeyAAD 生成绑定用户与记录 ID 的 v1 AAD，供 AES-GCM 校验密文归属。
// 输入为不透明 user_id 与已回填的主键；任意一方变化都会使旧密文无法解密。
func defaultKeyAAD(owner string, id int64) []byte {
	// 版本前缀纳入 AAD，防止将来更换密文格式后旧密文被跨版本误用；owner 原样参与不解析分隔符。
	return []byte(fmt.Sprintf("v1:%s:%d", owner, id))
}

// Create 校验名称与有效期后为 userID 生成新的普通 API Key，并持久化其摘要与前缀记录。
// name 会去除首尾空白，长度必须为 1-100 个 Unicode 字符；expiresIn 为秒，0 表示永久，
// 正数必须不超过 maxAPIKeyExpiresIn。返回完整明文与带主键的记录；明文只在此返回，
// 日志中的凭据信息只有前缀，不包含明文或摘要。校验或仓储失败时返回对应错误且不返回半成品。
func (s *APIKeyService) Create(ctx context.Context, userID, name string, expiresIn int64) (string, *model.APIKey, error) {
	normalized, err := normalizeAPIKeyName(name)
	if err != nil {
		return "", nil, err
	}
	plain, record, err := newKey(userID, normalized, expiresIn)
	if err != nil {
		return "", nil, err
	}
	// 仓储只收到含摘要的记录；Create 失败直接返回，不交付明文，避免客户端拿到未落库的 Key。
	if err := s.store.Create(ctx, record); err != nil {
		return "", nil, err
	}
	// 只记录 Key 元数据用于审计；不得记录 plain 或 KeyHash，否则会泄露完整凭据或其可验证摘要。
	s.log.Info("api key created",
		logger.RequestIDField(ctx),
		zap.String("user_id", userID),
		zap.Int64("api_key_id", record.ID),
		zap.String("key_prefix", record.KeyPrefix),
	)
	return plain, record, nil
}

// normalizeAPIKeyName 去除首尾空白后校验名称包含 1 到 maxAPIKeyNameRunes 个 Unicode 字符，
// 返回规范化名称；空值或超长返回 ErrInvalidAPIKeyName。
func normalizeAPIKeyName(name string) (string, error) {
	// 先规范化空白，避免纯空白名称通过非空校验。
	name = strings.TrimSpace(name)
	// 按 Unicode 码点而非字节数计数，与 MySQL varchar(100) 的字符语义一致并允许中文名称。
	count := utf8.RuneCountInString(name)
	if count == 0 || count > maxAPIKeyNameRunes {
		return "", ErrInvalidAPIKeyName
	}
	return name, nil
}

// hashAPIKey 返回持久化与校验共用的 SHA-256 摘要十六进制字符串。
// API Key 由高熵随机字节构成，直接 SHA-256 即可满足摘要不可逆与唯一索引需求，无需加盐慢哈希。
func hashAPIKey(plain string) string {
	digest := sha256.Sum256([]byte(plain))
	// 固定输出 64 字符小写十六进制，与 api_keys.key_hash 的 char(64) 列宽及唯一索引一致。
	return hex.EncodeToString(digest[:])
}

// newKey 校验有效期并生成一条尚未持久化的 active API Key 记录与对应明文。
// expiresIn 为秒：0 表示永不过期，负数或超过 maxAPIKeyExpiresIn 返回 ErrInvalidAPIKeyExpiresIn；
// 明文由 mg_ 前缀和 32 字节 crypto/rand 结果编码组成，记录只含摘要与展示前缀；
// 随机源失败返回包装错误。该函数不写数据库，主键与默认 Key 密文由调用方落库阶段补全。
func newKey(userID, name string, expiresIn int64) (string, *model.APIKey, error) {
	// 先校验范围，既拒绝负值也避免 int64 乘以 time.Second 溢出成负的 time.Duration。
	if expiresIn < 0 || expiresIn > maxAPIKeyExpiresIn {
		return "", nil, ErrInvalidAPIKeyExpiresIn
	}
	raw := make([]byte, apiKeyRandomBytes)
	// 使用 crypto/rand 提供不可预测熵；失败必须中止，不能回退到弱随机源。
	if _, err := rand.Read(raw); err != nil {
		return "", nil, fmt.Errorf("generate random bytes: %w", err)
	}
	// RawURLEncoding 无填充且 URL 安全，43 字符随机体连同 mg_ 前缀构成 256 位随机凭据。
	plain := apiKeyPrefix + base64.RawURLEncoding.EncodeToString(raw)
	// 统一使用 UTC 记录创建时间，避免跨时区比较过期时间时产生偏差。
	now := time.Now().UTC()

	record := &model.APIKey{
		UserID: userID,
		Name:   name,
		// 只保存固定长度展示前缀，便于用户识别 Key 而不暴露完整凭据。
		KeyPrefix: plain[:len(apiKeyPrefix)+apiKeyPrefixRandomLen],
		// 摘要作为数据库唯一校验值，绝不保存 plain；新 Key 默认处于 active 状态。
		KeyHash:   hashAPIKey(plain),
		Status:    model.APIKeyStatusActive,
		CreatedAt: now,
	}
	// 仅正数有效期写入 expires_at；0 保持 nil 表示永久，避免零值时间被误判为已过期。
	if expiresIn > 0 {
		expiresAt := now.Add(time.Duration(expiresIn) * time.Second)
		record.ExpiresAt = &expiresAt
	}

	return plain, record, nil
}

// CreateDefault 在当前用户的数据库事务与行锁下复用或重新签发默认 API Key，返回明文。
// 加解密、摘要完整性校验与损坏记录重签策略由本服务完成，仓储只执行事务内读写。
// 同一用户的并发请求由 LockActiveUser 串行化；成功提交后返回现有或新建 Key 的明文，
// 明文不落库且只随响应返回，复用现有默认 Key 时每次申请都会解密返回同一明文。
// 用户不存在或停用、事务失败时返回零值与错误。
func (s *APIKeyService) CreateDefault(ctx context.Context, userID string) (string, error) {
	var result string
	// 把加解密复用与撤销重签放在同一数据库事务，任一步失败都回滚，避免留下半初始化默认记录。
	err := s.store.DefaultKeyTransaction(ctx, func(tx repository.APIKeyTransaction) error {
		// 先锁启用用户行再查询，串行化同一用户并发申请，防止并发请求各自签发不同默认 Key。
		if err := tx.LockActiveUser(ctx, userID); err != nil {
			return err
		}
		// 只读取有效的 active 默认记录（密文非空且未过期）；存储错误直接中止事务。
		existing, err := tx.FindActiveDefault(ctx, userID, time.Now().UTC())
		if err != nil {
			return err
		}
		if existing != nil {
			if recovered, ok := s.openDefaultKey(existing, userID); ok {
				// 能解密且摘要一致时复用现有 Key，不轮换明文也不写库，明文仅用于本次响应。
				result = recovered
				return nil
			}
			// 无法解密或摘要不匹配的默认记录撤销后重新签发当前用户默认 Key。
			if err := tx.Delete(ctx, userID, existing.ID); err != nil {
				return err
			}
		}
		// 默认 Key 固定使用名称与永久有效期（expiresIn=0），凭据格式与普通 Key 相同。
		plain, key, err := newKey(userID, "默认 API Key", 0)
		if err != nil {
			return err
		}
		// 先插入记录取得自增主键，后续密文 AAD 必须绑定该 ID，不能等到事务外再补写。
		if err := tx.Create(ctx, key); err != nil {
			return err
		}
		// 分配 ID 后才能绑定 AAD，摘要和密文在同一个事务提交。
		if err := tx.UpdateEncrypted(ctx, userID, key.ID, s.sealDefaultKey(plain, userID, key.ID)); err != nil {
			return err
		}
		// 只有事务提交成功后外层才返回 result；回调失败时该明文随事务回滚一起丢弃。
		result = plain
		return nil
	})
	if err != nil {
		// 事务提交失败视为整体失败，不返回内存中的明文，防止客户端持有未提交凭据。
		return "", err
	}
	return result, nil
}

// Update 校验并规范化名称后修改归属当前用户的 API Key 标题。
// 只更新 name，不改变状态、有效期或用户归属；name 非法返回 ErrInvalidAPIKeyName，
// 记录不存在或不属于 userID 返回 ErrAPIKeyNotFound，仓储错误原样返回。
func (s *APIKeyService) Update(ctx context.Context, userID string, id int64, name string) error {
	// 复用创建时的规范化规则，保持写入与校验一致。
	normalized, err := normalizeAPIKeyName(name)
	if err != nil {
		return err
	}
	// 仓储按 userID 与 id 双重过滤，确保不能跨用户重命名；返回记录是否存在。
	found, err := s.store.Update(ctx, userID, id, normalized)
	if err != nil {
		return err
	}
	if !found {
		// 将范围外 ID 与不存在统一映射为 NotFound，避免泄露其他用户记录是否存在。
		return ErrAPIKeyNotFound
	}
	return nil
}

// List 按仓储返回顺序列出 userID 的全部 API Key 元数据（含已撤销记录）；
// 元数据不包含 encrypted_api_key 密文或明文。查询失败原样返回，空结果不是错误。
func (s *APIKeyService) List(ctx context.Context, userID string) ([]model.APIKey, error) {
	// 直接透传仓储结果；加密列由仓储列白名单排除，避免密文进入管理响应。
	return s.store.List(ctx, userID)
}

// Get 返回 userID 范围内指定 id 的 API Key 元数据，查询错误原样返回。
// 记录不存在或属于其他用户时统一返回 ErrAPIKeyNotFound；返回对象不含默认 Key 密文，
// 不能用于解密默认凭据。
func (s *APIKeyService) Get(ctx context.Context, userID string, id int64) (*model.APIKey, error) {
	key, err := s.store.Get(ctx, userID, id)
	if err != nil {
		return nil, err
	}
	if key == nil {
		// 不存在与跨用户查询统一返回 ErrAPIKeyNotFound，避免通过状态差异枚举他人 ID。
		return nil, ErrAPIKeyNotFound
	}
	return key, nil
}

// Delete 将 userID 范围内指定 id 的 Key 状态置为 revoked，记录保留用于审计。
// 已撤销记录再次 Delete 仍视为成功（幂等）；记录不存在或属于其他用户返回 ErrAPIKeyNotFound，
// 仓储错误原样返回。成功路径记录含 user_id 与 key_id 的撤销日志，不记录凭据。
func (s *APIKeyService) Delete(ctx context.Context, userID string, id int64) error {
	// 仓储按 userID 与 id 更新状态并返回记录是否存在；不物理删除，历史 Usage 仍按用户关联。
	found, err := s.store.Delete(ctx, userID, id)
	if err != nil {
		return err
	}
	if !found {
		return ErrAPIKeyNotFound
	}
	// 撤销审计日志只记录用户、Key ID 与请求 ID，避免记录明文或摘要。
	s.log.Info("api key revoked",
		logger.RequestIDField(ctx),
		zap.String("user_id", userID),
		zap.Int64("api_key_id", id),
	)
	return nil
}

// Validate 对调用方提供的明文计算 SHA-256 摘要并查找启用中的 active Key，校验过期后返回身份。
// 查询由仓储同时要求 Key 状态为 active 且所属账号仍启用；缺失、已撤销、账号停用或已过期
// 统一返回 ErrInvalidAPIKey，不区分为何无效。仓储错误原样返回。该方法是只读操作，
// 不更新最近使用时间，也不解析 mg_ 格式或长度，任意输入只经摘要查询处理。
func (s *APIKeyService) Validate(ctx context.Context, plainKey string) (Identity, error) {
	// 只按摘要查询，不比较明文，也不因格式错误短路；统一路径避免区分 Key 是否存在或格式。
	key, err := s.store.FindActiveByHash(ctx, hashAPIKey(plainKey))
	if err != nil {
		// 依赖数据库/连接错误原样上抛，由上层映射 500 而不是 401，避免把基础设施故障误报为凭据无效。
		return Identity{}, err
	}
	if key == nil {
		// 仓储只返回 active 且所属用户启用的记录；nil 表示不存在、已撤销或账号已停用。
		return Identity{}, ErrInvalidAPIKey
	}
	// 使用 !After 表示到期时刻本身即失效；当前时间取 UTC 与数据库时间语义一致。
	if key.ExpiresAt != nil && !key.ExpiresAt.After(time.Now().UTC()) {
		return Identity{}, ErrInvalidAPIKey
	}
	return Identity{UserID: key.UserID, APIKeyID: key.ID}, nil
}
