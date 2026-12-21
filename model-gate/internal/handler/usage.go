// usage.go 提供单 Run 查询与批量历史查询接口，按 JWT 认证得到的 user_id 隔离聚合结果。
// Handler 只提取认证身份、限制批量规模并转发查询；仓储 SQL 按用户范围过滤与聚合，service.UsageService 负责委托查询、转换契约与来源判定。
// 成功响应通过统一响应信封返回 Usage 数据，失败使用统一信封错误。
package handler

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
)

// runUsageQueryResponse 是批量 Usage 查询的显式成功响应结构。
type runUsageQueryResponse struct {
	Runs map[string]model.RunUsage `json:"runs"`
}

// maxUsageQueryRunIDs 限制单次批量查询去重后的 Run 数量，避免无界 IN 查询
// 和数据库占位符上限消耗数据库资源。
const maxUsageQueryRunIDs = 100

// RunUsage 处理 GET /v1/usage/runs/:run，返回当前 JWT 用户名下单 Run 的聚合用量。
// 路由由 JWTAuth 保护，run 取自路径参数；不存在的 Run 返回零值摘要与 unknown 来源而非错误。
// 存储查询失败只返回通用 500，不向调用方暴露内部错误细节。
func RunUsage(usage *service.UsageService) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 身份缺失时 currentUser 已写出 401；后续聚合严格按该 userID 限定范围。
		userID, ok := currentUser(c)
		if !ok {
			return
		}
		// service 委托仓储按 userID 过滤并聚合原始计量记录，范围外或不存在时返回零值摘要。
		summary, err := usage.ForRun(c.Request.Context(), userID, c.Param("run"))
		if err != nil {
			// 查询失败对外只返回通用 500，避免泄露数据库或仓储内部细节。
			response.Error(c, http.StatusInternalServerError, "cannot read run usage")
			return
		}
		// 成功直接返回 RunUsage 契约，空记录保持零值且 usage_source 为 unknown。
		response.Success(c, http.StatusOK, summary)
	}
}

// runUsageQueryRequest 是批量 Usage 查询的请求体，run_ids 为待聚合的 Run 标识列表。
type runUsageQueryRequest struct {
	RunIDs []string `json:"run_ids"`
}

// QueryRunUsage 处理 POST /v1/usage/query，批量聚合当前 JWT 用户名下有记录的 Run。
// 请求中的 run_id 先去重；去重后最多 maxUsageQueryRunIDs 个，超限按 400 拒绝。
// 请求体上限为 maxUsageRequestBytes；空输入返回空 map，查询失败返回通用 500，不暴露内部细节。
func QueryRunUsage(usage *service.UsageService) gin.HandlerFunc {
	return func(c *gin.Context) {
		// 身份缺失时 currentUser 已写出 401，不发起查询；有效身份按该 userID 过滤结果。
		userID, ok := currentUser(c)
		if !ok {
			return
		}
		// 有大小上限解码批量查询请求体；非法编码、超限或畸形 JSON 已由 decodeJSONBody 写出错误响应。
		var req runUsageQueryRequest
		if !decodeJSONBody(c, maxUsageRequestBytes, &req) {
			return
		}
		// 预分配去重后的切片与集合，seen 使用空结构体值以最小化哨兵集合内存。
		unique := make([]string, 0, len(req.RunIDs))
		seen := make(map[string]struct{}, len(req.RunIDs))
		for _, runID := range req.RunIDs {
			// 重复 run_id 直接跳过且不消耗配额，避免客户端重复项把有效请求挤成超限。
			if _, exists := seen[runID]; exists {
				continue
			}
			// 在占位前检查去重后的数量，既落实“去重后最多 100 个”语义，也限制数据库 IN 占位符数量。
			if len(unique) >= maxUsageQueryRunIDs {
				response.Error(c, http.StatusBadRequest, "too many run_ids")
				return
			}
			// 先标记再追加，保持首次出现顺序并确保后续重复项被识别。
			seen[runID] = struct{}{}
			unique = append(unique, runID)
		}
		// 空 unique 由 service 直接返回空 map 而不查库；非空时委托仓储按 userID 一次分组聚合。
		runs, err := usage.ForRuns(c.Request.Context(), userID, unique)
		if err != nil {
			// 查询失败对外返回通用 500，不暴露数据库或仓储内部细节。
			response.Error(c, http.StatusInternalServerError, "cannot read run usage")
			return
		}
		// 响应 map 以 RunID 为键，仅包含该用户范围内有记录的 Run。
		response.Success(c, http.StatusOK, runUsageQueryResponse{Runs: runs})
	}
}
