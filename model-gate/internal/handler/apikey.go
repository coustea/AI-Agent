// apikey.go 处理当前 JWT 用户的 API Key 创建、列表、详情、重命名与撤销请求。
// 管理请求已由 JWTAuth 认证，用户身份来自 JWT sub，路径不携带额外身份参数。
// Handler 只负责解析 HTTP 输入并把 service.APIKeyService 的业务/存储错误映射为统一响应，
// 不直接访问仓储，也不接触默认 Key 的加解密与明文持久化。
package handler

import (
	"errors"
	"net/http"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// createAPIKeyRequest 是创建 API Key 的请求体；expires_in 用指针区分缺省（nil）与 0（永不过期）。
type createAPIKeyRequest struct {
	Name      string `json:"name"`
	ExpiresIn *int64 `json:"expires_in"`
}

// apiKeyResponse 是对外暴露的 API Key 元数据视图，不包含明文、摘要或密文字段。
type apiKeyResponse struct {
	ID        int64      `json:"id"`
	Name      string     `json:"name"`
	KeyPrefix string     `json:"key_prefix"`
	Status    int16      `json:"status"`
	ExpiresAt *time.Time `json:"expires_at"`
	CreatedAt time.Time  `json:"created_at"`
}

// createAPIKeyResponse 是创建成功响应，嵌入元数据并附带仅本次返回的完整明文。
type createAPIKeyResponse struct {
	apiKeyResponse
	APIKey string `json:"api_key"`
}

// defaultAPIKeyResponse 是默认 API Key 接口的响应体，明文只用于当前调用。
type defaultAPIKeyResponse struct {
	APIKey string `json:"api_key"`
}

// APIKeyHandler 处理当前 JWT 用户的 API Key 管理请求。
type APIKeyHandler struct {
	keys *service.APIKeyService
	log  *zap.Logger
}

// NewAPIKeyHandler 创建 API Key 管理处理器。
// log 可为 nil，由 logger.Default 回退静默日志器，避免后续记录时解引用空指针。
func NewAPIKeyHandler(keys *service.APIKeyService, log *zap.Logger) *APIKeyHandler {
	// 依赖由调用方注入，处理器不构造 service；日志器由 logger.Default 归一以免 nil 导致后续记录崩溃。
	return &APIKeyHandler{keys: keys, log: logger.Default(log)}
}

// toAPIKeyResponse 把持久化记录投影为对外元数据视图，只复制公开字段，避免泄露摘要与密文字段。
func toAPIKeyResponse(key *model.APIKey) apiKeyResponse {
	// 逐字段显式复制而不是直接暴露模型，模型新增敏感列时也不会自动外泄。
	return apiKeyResponse{
		ID:        key.ID,
		Name:      key.Name,
		KeyPrefix: key.KeyPrefix,
		Status:    key.Status,
		ExpiresAt: key.ExpiresAt,
		CreatedAt: key.CreatedAt,
	}
}

// currentUser 返回认证中间件（JWTAuth 或 APIKeyAuth）写入上下文的当前用户 ID。
// 身份缺失或无效时 RequireIdentity 已写出 401 统一错误并返回 false，调用方必须立即返回。
func currentUser(c *gin.Context) (string, bool) {
	// 身份由 JWTAuth 或 APIKeyAuth 中间件写入上下文；这里只读取，不重新校验凭据或查询数据库。
	identity, ok := middleware.RequireIdentity(c)
	if !ok {
		return "", false
	}
	return identity.UserID, true
}

// respondAPIKeyServiceError 将可预期的业务错误映射为统一的错误响应。
// ErrAPIKeyNotFound 映射为 404，名称/有效期校验错误沿用服务层消息映射为 400。
// 返回 true 表示已写出响应，调用方必须立即返回；返回 false 表示未识别错误，由调用方记录日志并返回 500。
func respondAPIKeyServiceError(c *gin.Context, err error) bool {
	switch {
	case errors.Is(err, service.ErrAPIKeyNotFound):
		// 归属校验在 service 内完成，范围外的 Key 与不存在的 Key 统一表现为 404，避免枚举他人 ID。
		response.Error(c, http.StatusNotFound, "API key not found")
		return true
	case errors.Is(err, service.ErrInvalidAPIKeyName), errors.Is(err, service.ErrInvalidAPIKeyExpiresIn):
		// 校验错误消息由服务层定义，可安全展示给客户端，不包含内部细节。
		response.Error(c, http.StatusBadRequest, err.Error())
		return true
	}
	return false
}

// Create 为当前用户创建 API Key，完整明文只在本响应中返回一次。
// 请求体为 createAPIKeyRequest，expires_in 必填；名称规范化、随机凭据生成与摘要落库由 APIKeyService 完成。
// 成功返回 201 与包含明文的 createAPIKeyResponse；业务校验失败映射为 400，存储异常记录日志后返回 500。
func (a *APIKeyHandler) Create(c *gin.Context) {
	// 响应包含一次性明文凭据，必须在写响应头前禁止浏览器与中间代理缓存。
	c.Header("Cache-Control", "no-store")
	// 复用请求上下文，使客户端断开或超时时能取消下游数据库操作。
	ctx := c.Request.Context()
	// 身份缺失时 currentUser 已写出 401，后续逻辑不得继续。
	userID, ok := currentUser(c)
	if !ok {
		return
	}

	// 有大小上限地解码 JSON 体；非法 Content-Encoding、超限或尾随 JSON 已在内部写出错误响应。
	var req createAPIKeyRequest
	if !decodeJSONBody(c, maxAPIKeyRequestBytes, &req) {
		return
	}
	// 指针为 nil 表示请求省略 expires_in，必须与显式 0（永不过期）区分，不能用零值兜底。
	if req.ExpiresIn == nil {
		response.Error(c, http.StatusBadRequest, "expires_in is required")
		return
	}

	// 业务规则（名称长度、有效期范围、随机凭据生成与摘要落库）全部交给 service。
	plain, key, err := a.keys.Create(ctx, userID, req.Name, *req.ExpiresIn)
	if err != nil {
		// 已知业务错误直接写出对应 4xx；未知错误进入下方统一 500 分支。
		if respondAPIKeyServiceError(c, err) {
			return
		}
		// 内部原因只写入服务日志并用请求 ID 关联，对外返回通用 500 防止泄露存储细节。
		a.log.Error("create api key failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", userID),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to create api key")
		return
	}

	// 明文只存在于本次返回值，持久化层只保存摘要，因此必须在创建响应中原样交付。
	response.Success(c, http.StatusCreated, createAPIKeyResponse{
		apiKeyResponse: toAPIKeyResponse(key),
		APIKey:         plain,
	})
}

// CreateDefault 幂等创建或复用当前用户的默认 API Key，并返回仅当前调用可见的明文。
// 事务锁、加解密与损坏记录重签由 APIKeyService 保证；任何失败都视为服务不可用并返回 503。
func (a *APIKeyHandler) CreateDefault(c *gin.Context) {
	// 默认 Key 按 JWT 用户隔离；身份缺失时 currentUser 已写出 401。
	userID, ok := currentUser(c)
	if !ok {
		return
	}
	// 复用/重签判断在服务层事务内完成，Handler 不判断记录是否存在或是否需要解密。
	key, err := a.keys.CreateDefault(c.Request.Context(), userID)
	if err != nil {
		// 故障只记录请求 ID 与内部错误，对外返回通用 503，不回传加密或存储细节。
		a.log.Error("default api key unavailable", logger.RequestIDField(c.Request.Context()), zap.Error(err))
		response.Error(c, http.StatusServiceUnavailable, "default API key unavailable")
		return
	}
	// 明文响应禁止缓存；必须在 Success 写出响应头前设置 no-store。
	c.Header("Cache-Control", "no-store")
	response.Success(c, http.StatusOK, defaultAPIKeyResponse{APIKey: key})
}

// Update 只读取 name 修改标题，重命名不能修改有效期、状态或用户归属。
// 目标 ID 来自路径且与 JWT 用户共同限定；成功返回 200 空 data，非法名称 400，非本人或不存在 404。
func (a *APIKeyHandler) Update(c *gin.Context) {
	// 身份缺失时 currentUser 已写出 401。
	userID, ok := currentUser(c)
	if !ok {
		return
	}
	// 路径 id 非法时 parseAPIKeyID 已写出 400。
	id, ok := parseAPIKeyID(c)
	if !ok {
		return
	}
	// 只声明 name 字段，其他请求字段在解码时被忽略，从而无法借重命名修改有效期、状态或归属。
	var req struct {
		Name string `json:"name"`
	}
	// 有大小上限解码请求体，失败时内部已写出 400 或 413（超限）。
	if !decodeJSONBody(c, maxAPIKeyRequestBytes, &req) {
		return
	}
	if err := a.keys.Update(c.Request.Context(), userID, id, req.Name); err != nil {
		// 已知业务错误直接映射；否则仅记录请求 ID 与错误并返回通用 500，避免暴露 SQL 细节。
		if !respondAPIKeyServiceError(c, err) {
			a.log.Error("rename api key failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
			response.Error(c, http.StatusInternalServerError, "failed to rename api key")
		}
		return
	}
	// 重命名无返回数据，统一信封 data 为 null。
	response.Success(c, http.StatusOK, nil)
}

// List 返回当前用户的全部 API Key 元数据。
// 结果包含已撤销记录，仅投影 apiKeyResponse 公开字段，不含明文、摘要或密文；查询失败记录日志并返回 500。
func (a *APIKeyHandler) List(c *gin.Context) {
	ctx := c.Request.Context()
	// 身份缺失时 currentUser 已写出 401；全部查询都按该 userID 限定范围。
	userID, ok := currentUser(c)
	if !ok {
		return
	}

	keys, err := a.keys.List(ctx, userID)
	if err != nil {
		// 记录请求 ID 与用户 ID 便于关联排查，对外只返回通用 500。
		a.log.Error("list api keys failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", userID),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to list api keys")
		return
	}

	// 初始化非 nil 空切片，保证无记录时序列化为 [] 而不是 null。
	out := make([]apiKeyResponse, 0, len(keys))
	// 通过索引取元素地址传给投影函数，避免额外拷贝含摘要的整条记录。
	for i := range keys {
		out = append(out, toAPIKeyResponse(&keys[i]))
	}
	response.Success(c, http.StatusOK, out)
}

// Get 返回当前用户指定 API Key 的元数据，非本人 Key 视为不存在。
// 非法 id 返回 400，范围外或不存在统一映射为 404，避免向调用方暴露其他用户的 Key 是否存在。
func (a *APIKeyHandler) Get(c *gin.Context) {
	ctx := c.Request.Context()
	// 身份缺失时 currentUser 已写出 401。
	userID, ok := currentUser(c)
	if !ok {
		return
	}
	// 路径 id 非法时 parseAPIKeyID 已写出 400。
	id, ok := parseAPIKeyID(c)
	if !ok {
		return
	}

	key, err := a.keys.Get(ctx, userID, id)
	if err != nil {
		// 业务错误映射为 4xx；未知存储错误记录请求 ID、用户与 Key ID 后返回通用 500。
		if respondAPIKeyServiceError(c, err) {
			return
		}
		a.log.Error("get api key failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", userID),
			zap.Int64("api_key_id", id),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to get api key")
		return
	}
	// 只返回元数据视图，绝不包含明文或摘要。
	response.Success(c, http.StatusOK, toAPIKeyResponse(key))
}

// Delete 撤销当前用户的指定 API Key，记录保留用于审计。
// 撤销将状态置为 revoked 而非删除行；重复撤销保持幂等，但非本人或不存在返回 404。
func (a *APIKeyHandler) Delete(c *gin.Context) {
	ctx := c.Request.Context()
	// 身份缺失时 currentUser 已写出 401。
	userID, ok := currentUser(c)
	if !ok {
		return
	}
	// 路径 id 非法时 parseAPIKeyID 已写出 400。
	id, ok := parseAPIKeyID(c)
	if !ok {
		return
	}

	if err := a.keys.Delete(ctx, userID, id); err != nil {
		// 已知业务错误直接映射；未知存储错误记录请求 ID、用户与 Key ID 后返回通用 500。
		if respondAPIKeyServiceError(c, err) {
			return
		}
		a.log.Error("delete api key failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", userID),
			zap.Int64("api_key_id", id),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to delete api key")
		return
	}
	// 撤销成功无返回数据，统一信封 data 为 null。
	response.Success(c, http.StatusOK, nil)
}

// parseAPIKeyID 解析路径参数 id 为十进制 int64；非法输入写出 400 统一错误并返回 false，调用方须立即返回。
// 只做格式解析，不校验正数、存在性或用户归属，这些由后续 service 查询按用户范围约束。
func parseAPIKeyID(c *gin.Context) (int64, bool) {
	// ParseInt 失败说明路径不是合法数字标识，直接返回 400，避免畸形字符串进入查询层。
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.Error(c, http.StatusBadRequest, "invalid api key id")
		return 0, false
	}
	return id, true
}
