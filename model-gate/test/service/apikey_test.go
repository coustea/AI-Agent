// apikey_test.go 覆盖 API Key 服务的创建、名称校验、列表、详情、撤销与校验契约，
// 使用 SQLite 内存库和包装仓储验证参数边界、明文不落库、日志脱敏、用户隔离、
// 默认 Key 的密文归属绑定与摘要校验，以及单事务内先锁用户再查默认 Key 的顺序。
package service_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"strings"
	"testing"
	"time"

	applogger "github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

// openTestDB 创建独立的 SQLite 内存库并执行与生产一致的表迁移。
func openTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	// 按测试名生成共享内存 DSN，避免同包用例复用同一数据库而串扰数据。
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	// 静默 GORM 日志并启用错误翻译，减少测试噪声且让约束冲突按统一错误类型暴露。
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent), TranslateError: true})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// 限制单连接保证共享内存库在测试期间保持可见，并在用例结束时释放连接。
	sqlDB.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = sqlDB.Close() })
	// users 在生产由 Mentorly 建表，测试独立创建用户账号。
	if err := db.Exec("CREATE TABLE users (id TEXT PRIMARY KEY, status INTEGER NOT NULL)").Error; err != nil {
		t.Fatal(err)
	}
	// 预置启用用户：常规用户、多 Key 隔离用户和含冒号/斜杠的长不透明 ID 用户，覆盖 EXISTS 校验与行锁查询。
	for _, id := range []string{"u1", "same-user", "tenant:external/user@example.com-" + strings.Repeat("x", 100)} {
		if err := db.Exec("INSERT INTO users (id,status) VALUES (?,1)", id).Error; err != nil {
			t.Fatal(err)
		}
	}
	// 只迁移 ModelGate 自有表，保持表结构与索引和 MySQL 生产迁移一致，users 仍归属外部系统。
	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	return db
}

// assertNoSecretInLogs 断言日志字段不包含任何密钥原文或摘要。
func assertNoSecretInLogs(t *testing.T, fields map[string]any, values ...string) {
	t.Helper()
	// 日志上下文字段可能是任意类型，统一转成字符串后再做子串检查。
	for _, field := range fields {
		text, ok := field.(string)
		if !ok {
			text = fmt.Sprint(field)
		}
		// 任一字段命中给定密钥原文或摘要即判定泄露，避免只检查消息正文而漏掉结构化字段。
		for _, value := range values {
			if strings.Contains(text, value) {
				t.Fatalf("secret leaked in log field %q", text)
			}
		}
	}
}

// newTestAPIKeyService 用固定测试密钥构造服务，构造失败直接终止测试。
func newTestAPIKeyService(t *testing.T, db *gorm.DB, secret string, log *zap.Logger) *service.APIKeyService {
	t.Helper()
	// 注入真实 MySQL 仓储和指定日志器，确保测试覆盖服务与仓储协作而非模拟实现。
	svc, err := service.NewAPIKeyService(mysql.NewAPIKeyRepository(db), secret, log)
	if err != nil {
		t.Fatal(err)
	}
	return svc
}

// TestAPIKeyServiceRejectsInvalidSecret 验证默认 Key 加密密钥不足 32 字节或仅空白时启动失败。
func TestAPIKeyServiceRejectsInvalidSecret(t *testing.T) {
	db := openTestDB(t)
	// 覆盖空串、过短、纯空白填充和恰好少 1 字节的密钥，构造阶段必须全部拒绝。
	for _, secret := range []string{"", "short", strings.Repeat(" ", 32), strings.Repeat("x", 31)} {
		if _, err := service.NewAPIKeyService(mysql.NewAPIKeyRepository(db), secret, zap.NewNop()); err == nil {
			t.Fatalf("invalid encryption secret %q was accepted", secret)
		}
	}
}

// TestCreateValidateAPIKey 端到端验证 API Key 创建参数校验、凭据格式与摘要落库、日志脱敏、
// 有效期边界、列表与详情隔离，以及撤销后鉴权拒绝和状态持久化。
func TestCreateValidateAPIKey(t *testing.T) {
	// 使用独立内存库和可观察日志器，同时断言持久化结果与日志字段。
	db := openTestDB(t)
	// 按 Debug 级别捕获全部日志，后续按消息筛选创建事件。
	core, logs := observer.New(zap.DebugLevel)
	// 固定 32 字节测试密钥构造服务，保证用例可复现。
	svc := newTestAPIKeyService(t, db, "0123456789abcdef0123456789abcdef", zap.New(core))
	// 注入请求 ID，验证创建日志携带请求上下文。
	ctx := applogger.WithRequestID(t.Context(), "req-key-1")

	// 名称必须 1..100 字符，过期秒数必须是非负且可换算为 time.Duration 的整数。
	for _, name := range []string{"", "   ", strings.Repeat("你", 101)} {
		if _, _, err := svc.Create(ctx, "u1", name, 0); !errors.Is(err, service.ErrInvalidAPIKeyName) {
			t.Fatalf("invalid name %q: got %v, want ErrInvalidAPIKeyName", name, err)
		}
	}
	// 负数有效期在随机数生成和数据库写入前即被拒绝。
	if _, _, err := svc.Create(ctx, "u1", "valid", -1); !errors.Is(err, service.ErrInvalidAPIKeyExpiresIn) {
		t.Fatalf("negative expiry: got %v, want ErrInvalidAPIKeyExpiresIn", err)
	}
	// 超过 time.Duration 可表示秒数上限的输入必须拒绝，避免换算后溢出成负时长。
	if _, _, err := svc.Create(ctx, "u1", "valid", math.MaxInt64); !errors.Is(err, service.ErrInvalidAPIKeyExpiresIn) {
		t.Fatalf("overflow expiry: got %v, want ErrInvalidAPIKeyExpiresIn", err)
	}
	// 创建名称含首尾空白的 Key，验证服务规范化名称并只向调用方交付一次明文。
	plain, key, err := svc.Create(ctx, "u1", "  开发环境  ", 0)
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	// 明文格式固定为 mg_ 前缀加 32 字节随机数的无填充 Base64URL 编码，总长 46 字符。
	if !strings.HasPrefix(plain, "mg_") || len(plain) != 46 {
		t.Fatalf("unexpected key format: %q", plain)
	}
	// 记录应回填递增 ID，保存去空白名称、前 11 字符展示前缀、启用状态与所属用户。
	if key.ID == 0 || key.Name != "开发环境" || key.KeyPrefix != plain[:11] || key.Status != model.APIKeyStatusActive ||
		key.UserID != "u1" {
		t.Fatalf("unexpected record: %+v", key)
	}
	// 独立计算 SHA-256 十六进制摘要，确认记录摘要与明文一一对应。
	digest := sha256.Sum256([]byte(plain))
	if key.KeyHash != hex.EncodeToString(digest[:]) {
		t.Fatal("stored hash does not match SHA-256 of plaintext")
	}
	// 永久 Key 的过期时间必须是空指针，避免零值时间被误判为立即过期。
	if key.ExpiresAt != nil {
		t.Fatalf("permanent key must have nil expires_at: %v", key.ExpiresAt)
	}
	// 重新从数据库读取记录，仅确认摘要列未保存完整明文；展示前缀 KeyPrefix 仍按设计落库。
	var stored model.APIKey
	if err := db.First(&stored, key.ID).Error; err != nil {
		t.Fatal(err)
	}
	if stored.KeyHash == plain || strings.Contains(stored.KeyHash, plain) {
		t.Fatal("database must not store plaintext key")
	}

	// 日志必须包含用户/请求 ID 且不泄露完整 Key。
	entries := logs.FilterMessage("api key created").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 creation log, got %v", entries)
	}
	if fields := entries[0].ContextMap(); fields["request_id"] != "req-key-1" || fields["user_id"] != "u1" {
		t.Fatalf("unexpected creation log fields: %v", fields)
	}
	// 同时传入明文和摘要，防止日志以任何形式带出可重放凭据或摘要。
	assertNoSecretInLogs(t, entries[0].ContextMap(), plain, key.KeyHash)

	// 100 个 ASCII 字符达到名称列宽上界，边界内应允许创建。
	if _, _, err := svc.Create(ctx, "u1", strings.Repeat("a", 100), 0); err != nil {
		t.Fatalf("100-character name should be accepted: %v", err)
	}
	// 更新名称走同一规范化规则，纯空白名称必须返回参数错误。
	if err := svc.Update(ctx, "u1", key.ID, "   "); !errors.Is(err, service.ErrInvalidAPIKeyName) {
		t.Fatalf("blank update: got %v, want ErrInvalidAPIKeyName", err)
	}

	// 正数有效期用例：过期时间应为创建时刻加 30 天的非空 UTC 时间。
	before := time.Now().UTC()
	plain2, key2, err := svc.Create(ctx, "u1", "second", 30*24*3600)
	if err != nil {
		t.Fatal(err)
	}
	after := time.Now().UTC()
	// 每次生成独立随机字节，不同次创建的明文 Key 不可重复。
	if plain2 == plain {
		t.Fatal("generated keys must differ")
	}
	// 过期时间指针必须非空，且落在创建前后时刻加 30 天的 ±1 秒容差窗口内。
	if key2.ExpiresAt == nil || key2.ExpiresAt.Before(before.Add(30*24*time.Hour-time.Second)) || key2.ExpiresAt.After(after.Add(30*24*time.Hour+time.Second)) {
		t.Fatalf("unexpected expiration: %v", key2.ExpiresAt)
	}

	// Validate 确认所属用户启用，返回该用户及其 Key ID。
	identity, err := svc.Validate(ctx, plain)
	if err != nil {
		t.Fatalf("Validate failed: %v", err)
	}
	// 认证成功后的身份必须同时携带 Key 归属用户与记录主键，供鉴权和计量追溯。
	if identity.UserID != "u1" || identity.APIKeyID != key.ID {
		t.Fatalf("unexpected identity: %+v", identity)
	}
	// 覆盖空串、长度不足、前缀错误以及格式合法但未登记的明文，统一映射为 ErrInvalidAPIKey。
	for _, bad := range []string{"", "mg_short", "sk-" + plain[3:], "mg_" + strings.Repeat("A", 43)} {
		if _, err := svc.Validate(ctx, bad); !errors.Is(err, service.ErrInvalidAPIKey) {
			t.Fatalf("key %q: got %v, want service.ErrInvalidAPIKey", bad, err)
		}
	}

	// 过期 Key 不可用。
	// 直接把数据库中的 expires_at 改为过去时间，验证 service 对 active 记录也检查有效期。
	if err := db.Model(&model.APIKey{}).Where("id = ?", key2.ID).Update("expires_at", time.Now().UTC().Add(-time.Minute)).Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Validate(ctx, plain2); !errors.Is(err, service.ErrInvalidAPIKey) {
		t.Fatalf("expired key must be rejected, got %v", err)
	}

	// user_id 是不透明字符串，可包含冒号/斜杠/长文本，不受 UUID 格式或 36 字符限制。
	opaqueUser := "tenant:external/user@example.com-" + strings.Repeat("x", 100)
	// 为该长不透明用户创建普通 Key，确认 user_id 全链路不被格式假设截断。
	opaquePlain, _, err := svc.Create(ctx, opaqueUser, "opaque-user", 0)
	if err != nil {
		t.Fatal(err)
	}
	// 校验时通过 users 表 EXISTS 命中该外部用户，并原样返回其完整 user_id。
	if opaque, err := svc.Validate(ctx, opaquePlain); err != nil || opaque.UserID != opaqueUser {
		t.Fatalf("opaque user key must validate: %+v, %v", opaque, err)
	}

	// 上面的 100 字符边界测试会额外写入一条记录；清除后再验证本用例的列表契约。
	if err := db.Where("user_id = ? AND name = ?", "u1", strings.Repeat("a", 100)).Delete(&model.APIKey{}).Error; err != nil {
		t.Fatal(err)
	}

	// 列表返回当前用户的全部 Key 元数据（含已过期记录），排除其他用户且不泄露明文。
	list, err := svc.List(ctx, "u1")
	if err != nil {
		t.Fatal(err)
	}
	if len(list) != 2 {
		t.Fatalf("expected 2 keys, got %d", len(list))
	}
	for _, item := range list {
		if item.UserID != "u1" || item.KeyHash == plain {
			t.Fatal("list leaked other user or plaintext")
		}
	}

	// 详情与撤销都按 user_id 隔离。
	// 本人可读取详情，作为跨用户访问的对照基线。
	if _, err := svc.Get(ctx, "u1", key.ID); err != nil {
		t.Fatal(err)
	}
	// 其他用户按同一 ID 查询应视为不存在，不得泄露记录归属。
	if _, err := svc.Get(ctx, "u2", key.ID); !errors.Is(err, service.ErrAPIKeyNotFound) {
		t.Fatalf("cross-user Get: got %v, want service.ErrAPIKeyNotFound", err)
	}
	// 跨用户撤销仅断言按不存在处理并返回 ErrAPIKeyNotFound。
	if err := svc.Delete(ctx, "u2", key.ID); !errors.Is(err, service.ErrAPIKeyNotFound) {
		t.Fatalf("cross-user Delete: got %v", err)
	}
	// 本人撤销成功并将其状态置为 revoked。
	if err := svc.Delete(ctx, "u1", key.ID); err != nil {
		t.Fatal(err)
	}
	// 重复撤销必须保持幂等，避免客户端重试因记录已撤销而失败。
	if err := svc.Delete(ctx, "u1", key.ID); err != nil {
		t.Fatalf("idempotent Delete failed: %v", err)
	}
	// 已撤销 Key 即使未过期也必须被 Validate 拒绝。
	if _, err := svc.Validate(ctx, plain); !errors.Is(err, service.ErrInvalidAPIKey) {
		t.Fatalf("revoked key must be rejected, got %v", err)
	}
	// 详情仍可读取，并确认 revoked 状态已持久化而非仅在删除响应中体现。
	item, err := svc.Get(ctx, "u1", key.ID)
	if err != nil || item.Status != model.APIKeyStatusRevoked {
		t.Fatalf("revoked status not persisted: %+v, %v", item, err)
	}
}

// TestAPIKeyUserIsolation 验证同一用户的多把 Key 各自解析为独立身份且列表互不混淆，
// 而未创建任何 Key 的其他用户查询不到该用户的记录。
func TestAPIKeyUserIsolation(t *testing.T) {
	// 复用独立内存库和固定测试密钥服务，专注验证用户维度隔离。
	db := openTestDB(t)
	svc := newTestAPIKeyService(t, db, "0123456789abcdef0123456789abcdef", zap.NewNop())
	ctx := t.Context()

	// 为同一用户连续创建两把不同名称的 Key，验证二者共存且不覆盖。
	keyA, recordA, err := svc.Create(ctx, "same-user", "key-a", 0)
	if err != nil {
		t.Fatal(err)
	}
	keyB, recordB, err := svc.Create(ctx, "same-user", "key-b", 0)
	if err != nil {
		t.Fatal(err)
	}
	// 两把 Key 分别校验时必须映射到各自记录 ID，同时保持相同用户归属。
	if identity, err := svc.Validate(ctx, keyA); err != nil || identity.UserID != "same-user" || identity.APIKeyID != recordA.ID {
		t.Fatalf("key A: %+v, %v", identity, err)
	}
	if identity, err := svc.Validate(ctx, keyB); err != nil || identity.UserID != "same-user" || identity.APIKeyID != recordB.ID {
		t.Fatalf("key B: %+v, %v", identity, err)
	}
	// 当前用户列表应返回其全部两把 Key，证明查询按用户聚合而非只返回单条。
	list, err := svc.List(ctx, "same-user")
	if err != nil || len(list) != 2 {
		t.Fatalf("unexpected list: %+v, %v", list, err)
	}
	// 其他用户列表必须为空，防止同库记录跨用户泄露。
	otherList, err := svc.List(ctx, "other-user")
	if err != nil || len(otherList) != 0 {
		t.Fatalf("other user list leaked: %+v, %v", otherList, err)
	}
}

// testKeyHash 独立计算明文的 SHA-256 十六进制摘要，供默认 Key 测试构造篡改值和比对摘要契约。
func testKeyHash(plain string) string {
	// 与生产 hashAPIKey 使用相同算法，但它作为测试侧独立实现避免依赖未导出函数。
	digest := sha256.Sum256([]byte(plain))
	return hex.EncodeToString(digest[:])
}

// activeDefaultRow 查询指定用户最新一条带密文的启用默认 Key 记录，查询失败直接终止测试。
func activeDefaultRow(t *testing.T, db *gorm.DB, userID string) model.APIKey {
	t.Helper()
	var row model.APIKey
	// 按 ID 降序取最新 active 且 encrypted_api_key 非空的记录；测试中的默认 Key 永久有效，故未复现 FindActiveDefault 的过期时间过滤。
	if err := db.Where("user_id = ? AND status = ? AND encrypted_api_key IS NOT NULL",
		userID, model.APIKeyStatusActive).Order("id DESC").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	return row
}

// TestDefaultKeyCipherBindingAndHashChecks 验证默认 Key 密文绑定用户与记录 ID，
// 摘要被篡改或加密密钥变化时都拒绝复用并重新签发，密文中不出现明文。
func TestDefaultKeyCipherBindingAndHashChecks(t *testing.T) {
	// 固化 32 字节测试密钥，保证加解密相关子用例行为可复现。
	const secret = "0123456789abcdef0123456789abcdef"
	// 子用例一：把 u1 的密文复制到另一用户的活动默认行，验证 AAD 归属绑定阻止跨用户跨记录复用。
	t.Run("ciphertext copied across users and rows is reissued", func(t *testing.T) {
		db := openTestDB(t)
		svc := newTestAPIKeyService(t, db, secret, zap.NewNop())
		ctx := t.Context()
		// 为 u1 签发默认 Key，作为被复制的合法密文来源。
		aliceKey, err := svc.CreateDefault(ctx, "u1")
		if err != nil {
			t.Fatal(err)
		}
		// 读取 u1 最近一条默认记录，校验密文带 v1: 版本前缀、不含明文且摘要与明文一致。
		aliceRow := activeDefaultRow(t, db, "u1")
		if aliceRow.EncryptedAPIKey == nil || !strings.HasPrefix(*aliceRow.EncryptedAPIKey, "v1:") ||
			strings.Contains(*aliceRow.EncryptedAPIKey, aliceKey) || aliceRow.KeyHash != testKeyHash(aliceKey) {
			t.Fatalf("default key storage is not encrypted/opaque: %+v", aliceRow)
		}
		// 为另一用户签发默认 Key，随机明文必须与 u1 不同，且产生可覆盖的目标记录。
		bobKey, err := svc.CreateDefault(ctx, "same-user")
		if err != nil || bobKey == aliceKey {
			t.Fatalf("bob default key: %q, %v", bobKey, err)
		}
		bobRow := activeDefaultRow(t, db, "same-user")

		// 释放唯一摘要约束后，把 Alice 的有效密文与摘要复制到 Bob 的 active 默认记录。
		// 先改写 Alice 行摘要，避免随后把同一摘要写入 Bob 行时触发 key_hash 唯一索引冲突。
		if err := db.Model(&model.APIKey{}).Where("id = ?", aliceRow.ID).
			Update("key_hash", testKeyHash("freed")).Error; err != nil {
			t.Fatal(err)
		}
		// 将 Alice 的密文和摘要原样写入 Bob 行，模拟跨用户跨记录密文复制攻击。
		if err := db.Model(&model.APIKey{}).Where("id = ?", bobRow.ID).
			Updates(map[string]any{
				"encrypted_api_key": *aliceRow.EncryptedAPIKey,
				"key_hash":          aliceRow.KeyHash,
			}).Error; err != nil {
			t.Fatal(err)
		}
		// 再次为 Bob 申请默认 Key，服务应因 AAD 不匹配解密失败而撤销旧行并重签。
		reissued, err := svc.CreateDefault(ctx, "same-user")
		if err != nil {
			t.Fatal(err)
		}
		// 重签明文不能等于 Bob 旧明文或 Alice 明文，排除跨用户复用有效凭据。
		if reissued == bobKey || reissued == aliceKey {
			t.Fatalf("copied ciphertext was reused across user/row: got %q", reissued)
		}
		// 查询 Bob 全部带密文记录，验证旧行被撤销、新行启用且两条历史均保留。
		var rows []model.APIKey
		if err := db.Where("user_id = ? AND encrypted_api_key IS NOT NULL", "same-user").
			Order("id").Find(&rows).Error; err != nil || len(rows) != 2 {
			t.Fatalf("expected revoked and reissued default rows: count=%d err=%v", len(rows), err)
		}
		// 按 ID 顺序确认旧行变为 revoked，新行为 active 且摘要指向重签明文。
		if rows[0].ID != bobRow.ID || rows[0].Status != model.APIKeyStatusRevoked ||
			rows[1].Status != model.APIKeyStatusActive || rows[1].KeyHash != testKeyHash(reissued) {
			t.Fatalf("unexpected cross-user reissue lifecycle: %+v", rows)
		}
		// 新行保存非空密文，且密文文本中不出现重签明文。
		if rows[1].EncryptedAPIKey == nil || strings.Contains(*rows[1].EncryptedAPIKey, reissued) {
			t.Fatalf("reissued default key was not encrypted: %+v", rows[1])
		}
	})

	// 子用例二：篡改已存摘要但保留有效密文，验证摘要校验失败时重签。
	t.Run("tampered key hash is reissued", func(t *testing.T) {
		db := openTestDB(t)
		svc := newTestAPIKeyService(t, db, secret, zap.NewNop())
		ctx := t.Context()
		// 先签发一把默认 Key，作为后续篡改目标。
		firstKey, err := svc.CreateDefault(ctx, "u1")
		if err != nil {
			t.Fatal(err)
		}
		row := activeDefaultRow(t, db, "u1")
		// 只把 key_hash 改成不匹配值而保留密文，逼使解密后的摘要比对失败。
		if err := db.Model(&model.APIKey{}).Where("id = ?", row.ID).
			Update("key_hash", testKeyHash("tampered")).Error; err != nil {
			t.Fatal(err)
		}
		// 再次申请默认 Key，应换用新记录并重新签发凭据。
		secondKey, err := svc.CreateDefault(ctx, "u1")
		if err != nil {
			t.Fatal(err)
		}
		// 被篡改记录不能复用原有明文，必须生成新凭据。
		if secondKey == firstKey {
			t.Fatal("tampered default key hash must not reuse stored plaintext")
		}
		// 新的 active 默认行必须是不同 ID，且摘要与新明文匹配。
		active := activeDefaultRow(t, db, "u1")
		if active.ID == row.ID || active.KeyHash != testKeyHash(secondKey) {
			t.Fatalf("tampered row was not reissued: %+v", active)
		}
	})

	// 子用例三：让使用不同加密密钥的服务读取同一数据库，验证旧密文无法解密并被重签。
	t.Run("different encryption secret is reissued", func(t *testing.T) {
		db := openTestDB(t)
		repo := mysql.NewAPIKeyRepository(db)
		// 两个服务实例共享仓储，仅注入的 32 字节加密密钥不同，模拟密钥轮换或配置变更。
		svcOne, err := service.NewAPIKeyService(repo, secret, zap.NewNop())
		if err != nil {
			t.Fatal(err)
		}
		svcTwo, err := service.NewAPIKeyService(repo, "fedcba9876543210fedcba9876543210", zap.NewNop())
		if err != nil {
			t.Fatal(err)
		}
		ctx := t.Context()
		// 旧密钥服务签发默认 Key，数据库中留下只能由旧密钥解密的密文。
		firstKey, err := svcOne.CreateDefault(ctx, "u1")
		if err != nil {
			t.Fatal(err)
		}
		oldRow := activeDefaultRow(t, db, "u1")
		// 新密钥服务申请默认 Key，旧密文无法解密时应换用新记录并签发新凭据。
		secondKey, err := svcTwo.CreateDefault(ctx, "u1")
		if err != nil {
			t.Fatal(err)
		}
		// 旧密钥加密的明文绝不能被新密钥服务复用。
		if secondKey == firstKey {
			t.Fatal("different encryption secret must not decrypt existing default key")
		}
		// 新 active 行必须换用新 ID，且摘要对应新明文。
		active := activeDefaultRow(t, db, "u1")
		if active.ID == oldRow.ID || active.KeyHash != testKeyHash(secondKey) {
			t.Fatalf("row encrypted with old secret was not reissued: %+v", active)
		}
	})
}

// orderedAPIKeyRepository 包装真实仓储，记录默认 Key 事务内的调用顺序与事务次数。
type orderedAPIKeyRepository struct {
	repository.APIKeyRepository
	events  *[]string
	txCount *int
}

// DefaultKeyTransaction 递增事务计数，并把记录事件的事务包装对象交给业务回调。
func (r *orderedAPIKeyRepository) DefaultKeyTransaction(ctx context.Context, fn func(repository.APIKeyTransaction) error) error {
	// 每次进入事务都计数，测试据此确认默认 Key 签发只开启一个事务。
	*r.txCount++
	return r.APIKeyRepository.DefaultKeyTransaction(ctx, func(tx repository.APIKeyTransaction) error {
		// 包装真实事务对象并保留底层提交、回滚和行锁语义。
		return fn(orderedAPIKeyTransaction{APIKeyTransaction: tx, events: r.events})
	})
}

// orderedAPIKeyTransaction 包装真实事务对象，在关键步骤追加事件名供调用顺序断言。
type orderedAPIKeyTransaction struct {
	repository.APIKeyTransaction
	events *[]string
}

// LockActiveUser 记录 lock 事件后委托真实事务锁定启用用户行，保持原有加锁行为。
func (t orderedAPIKeyTransaction) LockActiveUser(ctx context.Context, userID string) error {
	// 在真实加锁前记录事件，事件顺序即服务实际调用顺序。
	*t.events = append(*t.events, "lock")
	return t.APIKeyTransaction.LockActiveUser(ctx, userID)
}

// FindActiveDefault 记录 find 事件后委托真实事务读取指定时间点的有效默认 Key。
func (t orderedAPIKeyTransaction) FindActiveDefault(ctx context.Context, userID string, now time.Time) (*model.APIKey, error) {
	// 在真实查询前记录事件，确保测试观察到的是业务调用的先后关系。
	*t.events = append(*t.events, "find")
	return t.APIKeyTransaction.FindActiveDefault(ctx, userID, now)
}

// TestDefaultKeyLocksUserBeforeLookupInSingleTransaction 验证服务在同一事务内先锁用户行再读取默认 Key。
// SQLite 会序列化并发事务，这里以包装仓储固定调用契约；MySQL 行锁并发行为需真实数据库验证。
func TestDefaultKeyLocksUserBeforeLookupInSingleTransaction(t *testing.T) {
	db := openTestDB(t)
	var events []string
	txCount := 0
	// 包装真实仓储以统计事务次数，并把事件写入共享切片供断言调用顺序。
	repo := &orderedAPIKeyRepository{
		APIKeyRepository: mysql.NewAPIKeyRepository(db),
		events:           &events,
		txCount:          &txCount,
	}
	// 固定 32 字节测试密钥构造服务，只替换仓储包装而不改变业务逻辑。
	svc, err := service.NewAPIKeyService(repo, "0123456789abcdef0123456789abcdef", zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	// 首次签发默认 Key 会走完整事务路径并产生 lock、find 事件。
	if _, err := svc.CreateDefault(t.Context(), "u1"); err != nil {
		t.Fatal(err)
	}
	// 整个签发流程只能开启一个事务，保证加锁与查询处于同一事务边界。
	if txCount != 1 {
		t.Fatalf("default key issuance used %d transactions, want 1", txCount)
	}
	// 事件顺序必须严格为先 lock 后 find，防止未持锁读取导致并发重复签发。
	if got := strings.Join(events, ","); got != "lock,find" {
		t.Fatalf("transaction operation order = %q, want lock,find", got)
	}
}
