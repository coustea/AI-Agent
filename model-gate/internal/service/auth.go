// auth.go 使用 golang-jwt 验证外部签发的 HS256 JWT，并通过注入的 activeUser 回调确认账号是否仍启用。
// 账号状态查询由调用方连接 users 表，本服务不直接访问数据库；凭据无效统一映射为 ErrInvalidToken。
package service

import (
	"context"
	"errors"
	"strings"

	"github.com/golang-jwt/jwt/v5"
)

// ErrInvalidToken 表示 JWT 格式、算法、签名、声明或账号状态无效，是认证中间件映射 401 的哨兵错误；
// 账号查询失败的底层错误不用它包装，以免被误判为客户端凭据错误。
var ErrInvalidToken = errors.New("invalid token")

// AuthService 持有 HS256 共享密钥与账号状态查询回调，负责外部 JWT 校验和账号启用检查。
// 构造后字段只读、可并发调用 VerifyJWT；activeUser 的实际查询实现（通常访问 users 表）由装配层注入。
type AuthService struct {
	secret     []byte
	activeUser func(context.Context, string) (bool, error)
}

// NewAuthService 构造账号认证服务，保存去除首尾空白后的 JWT 密钥与 activeUser 回调。
// 密钥非空约束由配置加载阶段校验；即便为空，VerifyJWT 也会 fail-closed 返回 ErrInvalidToken。
// 调用方必须保证 activeUser 非 nil，否则通过声明校验的有效令牌会在账号检查处触发 panic。
func NewAuthService(secret string, activeUser func(context.Context, string) (bool, error)) *AuthService {
	// 去除配置换行等首尾空白，确保验签密钥与签发方按同一值计算，配置残留空白会导致所有令牌失效。
	// activeUser 以回调注入，认证服务不直接依赖数据库实现，便于装配与测试替换。
	return &AuthService{secret: []byte(strings.TrimSpace(secret)), activeUser: activeUser}
}

// VerifyJWT 校验 token 是否为由本服务密钥签发的合法 HS256 JWT，并确认账号仍启用。
// 必须存在 exp，nbf 存在时由库校验生效时间，sub 去除首尾空白后不能为空；成功后返回仅含 UserID
// 的 Identity（APIKeyID 为 0）。nil 接收者或空密钥同样拒绝。账号查询在签名与声明校验通过后才执行：
// 查询失败原样返回底层错误，其余格式、算法、签名、过期、声明或停用账号错误统一映射为
// ErrInvalidToken，避免上层把凭据错误记为 500 或泄露具体拒绝原因。
func (a *AuthService) VerifyJWT(ctx context.Context, token string) (Identity, error) {
	// 空密钥时任何签名都可伪造，必须在解析前 fail-closed；nil 接收者同样返回统一无效错误。
	if a == nil || len(a.secret) == 0 {
		return Identity{}, ErrInvalidToken
	}
	// 仅解码标准注册声明；exp/nbf 由库校验，sub 随后手动检查，不读取自定义命名字段。
	var claims jwt.RegisteredClaims
	// keyfunc 恒返回服务密钥，实际算法由下方白名单限定为 HS256，防止 alg 混淆或 none 攻击。
	parsed, err := jwt.ParseWithClaims(token, &claims, func(*jwt.Token) (any, error) {
		return a.secret, nil
	},
		// 固定 HS256 白名单，防止 alg 混淆；exp 必须存在，nbf 存在时由库自动校验。
		jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}),
		jwt.WithExpirationRequired(),
	)
	if err != nil || !parsed.Valid {
		// 统一映射为哨兵错误，不区分签名错误、算法不符或过期；否则中间件会把非哨兵错误当 500。
		return Identity{}, ErrInvalidToken
	}
	// 规范化 subject 去除空白，并复用规范化结果作为账号查询键与返回身份。
	userID := strings.TrimSpace(claims.Subject)
	if userID == "" {
		// 空白 sub 不能产生空用户身份，避免绕过用户维度隔离。
		return Identity{}, ErrInvalidToken
	}
	// 每次请求实时查询账号状态，不做本地缓存，确保停用立即生效。
	// 账号被停用或删除后，尚未到期的 JWT 也不能继续管理 Key。
	active, err := a.activeUser(ctx, userID)
	if err != nil {
		// 数据库/回调故障保持原错误，让中间件记录内部错误并返回 500，而不是伪装成凭据无效。
		return Identity{}, err
	}
	if !active {
		// 签名有效但账号已停用或删除，与非法令牌同样返回 ErrInvalidToken。
		return Identity{}, ErrInvalidToken
	}
	return Identity{UserID: userID}, nil
}
