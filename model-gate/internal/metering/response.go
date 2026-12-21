// response.go 属于 metering 包，负责写出上游模型响应、驱动调用结算并按快照写出重放响应。
// SSE 与透传响应把上游原始字节实时转发给客户端：SSE 由 sse.go 的解析器/观察器旁路消费，
// 2xx 非流式 JSON 先有界缓冲并由 normalize.go 决定 Usage，再通过 CallSettlement 落库 completed
// 或 unknown（超过缓冲上限后改为透传并记 unknown）。本文件不实现 SSE 分帧或 Usage 解析估算。
// ResponseWriter 用独立候选头表隔离上游头与网关基线，提交最终响应或写出错误时再合并/恢复。
package metering

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
)

const (
	// 重放快照中单个响应头值的长度上限，防止异常上游用超长头撑大数据库 replay_json。
	maxReplayHeaderJSON = 4 << 10
	// 非流式 JSON 正常远小于该上限；超限时改为透传并标记 unknown，避免异常上游耗尽内存。
	maxBufferedResponseBytes = 8 << 20
)

// responseMode 决定如何观察上游响应体，且不改变发给客户端的字节（除正常的 JSON
// Usage 归一化）。
type responseMode int

const (
	// modeUndecided 是 WriteHeader 前的零值：尚未获得最终状态码与 Content-Type，Flush 不得提前提交。
	modeUndecided responseMode = iota
	// modeBuffer 缓冲 2xx JSON 正文，等待 Finish 归一化 Usage 后再写出并重算 Content-Length。
	modeBuffer
	// modePassthrough 原样实时转发非 2xx/非 JSON 响应或超出缓冲上限的正文，Usage 记 unknown。
	modePassthrough
	// modeSSE 实时转发 200 流式事件流，并把实际写出的字节旁路交给有界 SSE 解析器。
	modeSSE
)

// responseModeFor 根据上游状态码、Content-Type 与请求流式意图选择响应观察模式。
// status 为已收到的最终状态码；contentType 允许带参数且大小写不固定；requestStream 来自
// 客户端请求的 stream 意图。只有 200 + 请求流式 + text/event-stream 才启用 SSE，
// 仅 2xx + application/json 才缓冲，其余（错误页、其它类型）一律透传且不解析正文。
func responseModeFor(status int, contentType string, requestStream bool) responseMode {
	// Content-Type 头大小写与参数不固定，先统一小写，后续只做前缀匹配即可覆盖带 charset 的值。
	contentType = strings.ToLower(contentType)
	switch {
	case status == http.StatusOK && requestStream && strings.HasPrefix(contentType, "text/event-stream"):
		// SSE 观察器依赖 200 事件流协议；其它状态或未请求流式时按普通响应处理，避免误解析错误页。
		return modeSSE
	case status >= http.StatusOK && status < http.StatusMultipleChoices && strings.HasPrefix(contentType, "application/json"):
		// 2xx JSON 进入有界缓冲，Finish 才能改写 usage 并重算 Content-Length；非 JSON 或错误状态透传。
		return modeBuffer
	default:
		// 非 2xx、非 JSON 或未声明类型的响应没有可安全归一化的 Usage，原样透传并在 Finish 记 unknown。
		return modePassthrough
	}
}

// ResponseWriter 位于 httputil.ReverseProxy 与真实客户端写出器之间：转发上游字节，
// 对 2xx JSON 做有界缓冲，记录上游读取与下游写出结果，并在 Finish 时决定调用终态。
// 它不是并发安全的；同一响应生命周期内的方法需顺序调用，且必须在代理返回后调用 Finish。
type ResponseWriter struct {
	// underlying 是真实客户端写出器；候选头表与缓冲都隔离在这层包装之上。
	underlying    http.ResponseWriter
	settlement    *CallSettlement
	requestStream bool
	status        int
	// wroteHeader 只在收到最终状态码后置位；1xx 既不置位也不选择模式，重复最终 WriteHeader 会被忽略。
	wroteHeader bool
	mode        responseMode
	// buf 只在 modeBuffer 阶段保存待归一化的 2xx JSON；超出上限时由 passthroughBuffered 冲刷。
	buf bytes.Buffer
	// sse 只在 modeSSE 时非 nil，Write 旁路喂入真实写出的字节，Finish 读取其结算状态。
	sse *sseParser

	// baseHeader 是构造时网关中间件已设置的响应头；与候选头表隔离，避免上游 1xx 清空头表或错误路径透出上游响应头。
	baseHeader http.Header
	// header 是上游候选头表，提交时覆盖到基线响应头之上。
	header http.Header

	readEOF  bool
	readErr  error
	writeErr error
	// finished 保证 Finish 幂等：同一响应最多产生一个 completed/unknown 终态。
	finished bool
	// 保证同一次响应最多结算一次 unknown，避免多条失败路径重复写库与刷日志。
	unknownMarked bool
}

// markUnknown 幂等地把本次调用标记为 unknown，避免多条错误路径重复写库与刷日志。
// reason 是写入告警日志的稳定诊断原因，cause 可为 nil；首次调用生效，后续调用被忽略。
// 副作用是持久化 unknown 终态并停止租约、取消调用上下文，因此不能在仍需转发响应体时提前调用。
func (w *ResponseWriter) markUnknown(reason string, cause error) {
	if w.unknownMarked {
		// 多个错误/终态路径可能先后到达；只保留首个原因，避免重复写库和刷告警。
		return
	}
	// 先置位再调用外部结算，确保结算路径再次触发时看到已处理状态且不覆盖首个原因。
	w.unknownMarked = true
	// 立即尽力把 pending 行原子更新为 unknown；该调用还会停止租约心跳并取消上游请求上下文。
	w.settlement.Unknown(reason, cause)
}

// NewResponseWriter 创建单次响应的观察写出器，此时响应头尚未产生。
// 构造时快照网关基线响应头，并初始化独立候选头表供上游读写。
// underlying 与 settlement 必须非 nil；requestStream 表示客户端请求是否声明流式，
// 仅用于选择 SSE 观察模式。调用前网关中间件已设置的请求 ID/CORS 等头会被当作基线。
func NewResponseWriter(underlying http.ResponseWriter, settlement *CallSettlement, requestStream bool) *ResponseWriter {
	// 构造时克隆基线头，确保上游头及 1xx 清理只作用于候选表，错误路径仍能恢复网关头。
	baseHeader := underlying.Header().Clone()
	// 返回值以该快照的独立副本初始化候选表，与基线克隆隔离，避免上游修改回写基线或丢失未覆盖的网关头。
	return &ResponseWriter{
		underlying: underlying, settlement: settlement, requestStream: requestStream,
		baseHeader: baseHeader, header: baseHeader.Clone(),
	}
}

// Header 返回本响应的候选头表；普通响应仅在 commitHeader 时合并到底层，错误写出前则丢弃候选头并恢复基线。
// ReverseProxy 与上游头写入都落在候选表，直接修改返回值不会立即影响客户端；
// 提交后普通头的更改不再生效，仅 Trailer 等收尾头由 syncCommittedHeader 同步。
func (w *ResponseWriter) Header() http.Header { return w.header }

// Unwrap 让 net/http 响应控制器拿到真实写出器。
// 仅用于 http.ResponseController 探测 Flush 等底层能力；绕过本包装直接写头或写正文会破坏头隔离与计量观察。
func (w *ResponseWriter) Unwrap() http.ResponseWriter { return w.underlying }

// restoreBaseHeader 恢复构造时的网关响应头基线，丢弃全部上游候选头。
// 通过清空而非替换 map 保留底层 Header 的引用；值切片做深拷贝，避免与 baseHeader 共享底层数组。
func (w *ResponseWriter) restoreBaseHeader() {
	dst := w.underlying.Header()
	// 原地清空底层 Header，保留 net/http 已持有的 map 引用，同时移除上游/候选路径残留的头。
	clear(dst)
	for name, values := range w.baseHeader {
		// 深拷贝值切片，防止底层后续 Header.Add 等操作反向修改快照，保证多次恢复结果一致。
		dst[name] = append([]string(nil), values...)
	}
}

// commitHeader 将网关基线与当前候选头上游响应头合并后写到底层写出器。
// 先恢复基线再按名字整体覆盖候选值（不是追加），同名头以候选表为准；只应在最终状态码首次提交前调用。
func (w *ResponseWriter) commitHeader() {
	// 先恢复基线，确保上游未提供的网关头（请求 ID、CORS 等）仍在，并清除底层头的残留修改。
	w.restoreBaseHeader()
	dst := w.underlying.Header()
	for name, values := range w.header {
		// 整体覆盖而非追加，避免同名头出现两份值；复制切片避免后续 Header.Add 改写底层已提交值。
		dst[name] = append([]string(nil), values...)
	}
}

// syncCommittedHeader 在非缓冲响应提交后同步上游收尾写入的 Trailer 等头；
// 已发送的普通响应头不会被底层再次采纳，只让预声明的 Trailer 值随结束帧发出。
// 仅由 Finish 在响应体复制完成后调用；不能恢复基线或重复 WriteHeader，否则会破坏已提交响应。
func (w *ResponseWriter) syncCommittedHeader() {
	dst := w.underlying.Header()
	for name, values := range w.header {
		// 覆盖候选表的当前值（含复制期间才填充的 Trailer），不清理已提交头，也不重写状态码。
		dst[name] = append([]string(nil), values...)
	}
}

// WriteHeader 根据上游实际状态码与 Content-Type 选择观察模式。非 2xx 与非 JSON
// 响应原样透传；1xx 仅转发状态，不提交候选头，避免消耗最终响应头表。
// 最终 WriteHeader 只生效一次；缓冲 JSON 延迟到底层提交，其余模式立即合并候选头并写状态码。
// 调用前 ReverseProxy 已在候选头表中设置上游响应头；wroteHeader 置位后重复调用被忽略。
func (w *ResponseWriter) WriteHeader(status int) {
	if w.wroteHeader {
		// 防止重复调用改写 status/mode 或重建 SSE 解析器，干扰已选定的响应结算路径。
		return
	}
	// ReverseProxy 可能先转发 1xx 信息响应；它们不是最终状态，不能用来选择模式。
	if status >= 100 && status < 200 {
		// 1xx 可多次出现且不置 wroteHeader、不提交候选头；候选头完整留给最终响应。
		w.underlying.WriteHeader(status)
		return
	}
	// 先置位再选模式，记录最终状态；只有最终响应才参与结算和错误页改写。
	w.wroteHeader = true
	w.status = status
	// 必须读取候选头表的 Content-Type：上游头尚未提交，候选表才反映本次响应的真实类型。
	w.mode = responseModeFor(status, w.Header().Get("Content-Type"), w.requestStream)
	if w.mode == modeSSE {
		// 只为最终 SSE 响应分配有界解析器；其它模式 sse 保持 nil，避免无谓的缓冲状态。
		w.sse = newSSEParser()
	}
	if w.mode != modeBuffer {
		// 透传与 SSE 立即提交候选头和状态；缓冲 JSON 等 Finish 归一化 Usage 后再写，保留改发 502/503 的机会。
		w.commitHeader()
		w.underlying.WriteHeader(status)
	}
}

// Write 在流式模式下先写客户端，再把同一份字节交给有界解析器；解析失败只影响
// Usage 是否可确认，绝不中断转发。
// 实现 http.ResponseWriter：缓冲模式只累加到有界内存，超限时切透传并冲刷旧数据；
// 未先 WriteHeader 时隐式提交 200。返回写到底层的字节数与错误；缓冲接收成功返回 len(p)。
func (w *ResponseWriter) Write(p []byte) (int, error) {
	if !w.wroteHeader {
		// 遵循 http.ResponseWriter 契约：Write 前未设置状态时隐式 200，并据此选择观察模式。
		w.WriteHeader(http.StatusOK)
	}
	switch w.mode {
	case modeBuffer:
		if w.buf.Len()+len(p) > maxBufferedResponseBytes {
			// 以追加后的总字节数判断上限，保证缓冲内存有界；超限不截断旧正文，交给透传路径按原序冲刷。
			return w.passthroughBuffered(p)
		}
		return w.buf.Write(p)
	case modeSSE:
		// SSE 先写客户端，只把成功写出的 p[:n] 喂给解析器，保证解析字节流与客户端收到的流严格一致。
		n, err := w.underlying.Write(p)
		if n > 0 {
			w.sse.consume(p[:n])
		}
		if err != nil {
			// 记录下游写失败，Finish 会据此把这轮流判为不完整并记 unknown，绝不能按估算输出 completed。
			w.writeErr = err
			return n, err
		}
		if n != len(p) {
			// 底层返回短写但无错误违反 io.Writer 契约；主动补记 ErrShortWrite，防止截断被当作正常完成。
			w.writeErr = io.ErrShortWrite
			return n, io.ErrShortWrite
		}
		return n, nil
	default:
		// 透传模式不缓冲也不解析：直接转发并保留底层错误给 ReverseProxy 终止复制；终态本就是 unknown。
		n, err := w.underlying.Write(p)
		if err != nil {
			w.writeErr = err
		}
		return n, err
	}
}

// passthroughBuffered 在非流式 JSON 超过缓冲上限时切换到透传，先冲刷已缓冲字节，
// 再写出当前字节；调用方仍拿到原始响应内容，Usage 由 Finish 在复制结束后标为 unknown。
// 此时不能提前 markUnknown，否则会取消调用上下文并中断仍在上游复制中的响应体。
// p 是触发超限的当前上游数据块；返回本次从 p 实际写出的字节数，若旧缓冲冲刷失败则返回 (0, err)。
// 仅由 Write 在 modeBuffer 下调用，调用时最终状态码与候选头尚未提交给底层。
func (w *ResponseWriter) passthroughBuffered(p []byte) (int, error) {
	// 先切换模式再提交状态，确保后续写入与 Finish 都按透传处理，不再尝试缓冲结算。
	w.mode = modePassthrough
	// 首次实际写底层前一次性提交候选头与 2xx 状态；此后无法改发 502/503，Usage 终态只能是 unknown。
	w.commitHeader()
	w.underlying.WriteHeader(w.status)
	if w.buf.Len() > 0 {
		// 已接受的旧字节必须按原顺序先于触发超限的当前块写出，保证客户端看到完整上游响应。
		buffered := w.buf.Bytes()
		n, err := w.underlying.Write(buffered)
		if err != nil {
			// 旧缓冲写失败时当前 p 尚未写出，按 io.Writer 语义返回 (0, err) 并记录 writeErr。
			w.writeErr = err
			return 0, err
		}
		if n != len(buffered) {
			// 底层短写无错误同样按 ErrShortWrite 处理；模式已切透传，Finish 会记 unknown。
			w.writeErr = io.ErrShortWrite
			return 0, io.ErrShortWrite
		}
		// 旧缓冲已全部写出，立即清空释放大响应占用的内存，且不再保留副本。
		w.buf.Reset()
	}
	// 冲刷完旧缓冲后再写当前块；本次返回值只统计 p 实际写出的字节。
	n, err := w.underlying.Write(p)
	if err != nil {
		// 当前块写失败记录 writeErr 并原样返回，复制将在剩余上游数据前停止。
		w.writeErr = err
		return n, err
	}
	if n != len(p) {
		// 当前块短写同样规范化为 ErrShortWrite，与 SSE 分支保持一致的失败判定。
		w.writeErr = io.ErrShortWrite
		return n, io.ErrShortWrite
	}
	return n, nil
}

// Flush 在 SSE/透传模式下立即刷新；缓冲 JSON 要等 Usage 确定后才写出。
// modeUndecided 与 modeBuffer 均不刷新：此时提前提交头或字节会让随后的 Usage 归一化与
// 错误改写失去机会。仅当底层实现 http.Flusher 时真正刷新，否则静默降级；本方法实现
// Flush 本身让 ReverseProxy 能识别流式输出。
func (w *ResponseWriter) Flush() {
	if w.mode == modeBuffer || w.mode == modeUndecided {
		// 缓冲 JSON 及尚未确定模式的响应必须保持未提交状态，过早刷新会绕过 Usage 归一化/错误页改写。
		return
	}
	if flusher, ok := w.underlying.(http.Flusher); ok {
		// 底层可能被其它包装器包裹而不实现 Flusher；只做能力探测，不支持时静默跳过。
		flusher.Flush()
	}
}

// ObserveBody 包装上游响应体，记录传输读取是干净 EOF 还是中途出错，从而区分
// 真正完成的流与中途断开的流。
// body 必须非 nil；返回值委托 Close 且不额外缓冲，必须在开始读取响应体前包装；
// 包装后应由返回的 ReadCloser 独占读取，不能再直接读 body 或并发读取。
func (w *ResponseWriter) ObserveBody(body io.ReadCloser) io.ReadCloser {
	// 返回透明观察包装器：仅把读取终止状态写回 w，不改变字节内容、不增加缓冲，供 Finish 判断完整性。
	return &observedBody{ReadCloser: body, writer: w}
}

// observedBody 只记录读取终止，不增加任何缓冲。
// 其 Read 透明转发数据并观察错误，Close 完全委托底层 ReadCloser。
type observedBody struct {
	io.ReadCloser
	writer *ResponseWriter
}

// Read 在不改变返回数据的前提下记录传输终止状态。
// 缓冲模式尚未向客户端提交字节；把非 EOF 读错误收敛为 EOF，避免真实 http.Server 下
// ReverseProxy 以 ErrAbortHandler 中断连接而丢失 Finish 要写出的 502/503。
// readEOF 保持 false，finishBuffer 仍据此把这次响应判为中断。
// p 与返回值遵循 io.Reader 契约，n>0 与 err 可同时返回；实现不做首错保护，由调用方停止后续读取。
func (b *observedBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if err != nil {
		if errors.Is(err, io.EOF) {
			// 只有真实 EOF 才代表上游干净读完整；n>0 伴 EOF 时本次字节仍按原返回值交给调用方。
			b.writer.readEOF = true
		} else {
			// 非 EOF 错误表示上游传输中断，记录原始传输错误作为 Finish 写 unknown 的日志原因；502/503 只由调用上下文是否已取消决定。
			b.writer.readErr = err
			if b.writer.mode == modeBuffer {
				// 仅在缓冲模式把传输错误收敛为 EOF，防止 ReverseProxy 在真实 http.Server 中断连，
				// 使 Finish 来不及写 502/503；readEOF 仍为 false，finishBuffer 会据此判中断。
				return n, io.EOF
			}
			// 非缓冲模式保留原始错误，让 ReverseProxy 立即停止复制；流已提交字节，不能伪装正常 EOF。
		}
	}
	return n, err
}

// Finish 是所有响应路径唯一的终态入口，保证活跃的 Pending 调用一定会转为
// completed 或 unknown。
// 必须在 ReverseProxy 返回、响应体复制结束之后调用一次；重复调用由 finished 幂等忽略。
// 缓冲模式在此写出最终响应体，SSE/透传模式只同步收尾头；不返回错误，持久化失败由 CallSettlement 兜底。
func (w *ResponseWriter) Finish() {
	if w.finished {
		// 防御 defer 与显式调用重复执行；同一响应已结算后不得再次写响应体或错误页。
		return
	}
	// 先置位再进入分支，避免结算路径再次触发 Finish 时重入。
	w.finished = true
	if !w.wroteHeader {
		// 必须在 markUnknown 释放租约并取消调用上下文之前快照租约状态，否则健康租约也会被误判为 503。
		leaseUnavailable := w.settlement.ctx().Err() != nil
		w.markUnknown("upstream returned no response", nil)
		// 上游/代理未提交任何最终响应头仍要结束 pending；客户端已取消时 writeTerminalError 会跳过写响应。
		w.writeTerminalError("upstream returned no response", leaseUnavailable)
		return
	}
	switch w.mode {
	case modeBuffer:
		// 2xx JSON 尚未向客户端提交，先在 finishBuffer 中完成 Usage 结算并写出最终正文。
		w.finishBuffer()
	case modeSSE:
		// SSE 正文已实时转发，只需冲刷 EOF 尾部并结算；随后同步复制期间写入的收尾头。
		w.finishSSE()
		w.syncCommittedHeader()
	default:
		// 非 2xx、非 JSON 或缓冲超限后的透传响应无法可靠解析 Usage，统一记 unknown；仍同步收尾头。
		w.markUnknown("upstream response has no parseable usage", nil)
		w.syncCommittedHeader()
	}
}

// finishBuffer 处理成功的非流式 JSON 响应：先归一化或估算 Usage、持久化 completed
// 行，再写出最终响应体。
// 调用前提是 modeBuffer 且已收到最终 WriteHeader，此时上游字节全部保存在 w.buf、尚未写底层。
// 传输中断或上下文取消走 unknown 并尽量返回 502/503；解析/Usage 失败虽记 unknown，仍原样写出上游正文。
// 副作用是可能写库、停止租约与取消调用上下文，并最终提交客户端响应。
func (w *ResponseWriter) finishBuffer() {
	body := w.buf.Bytes()
	// 缓冲失败分支共享同一结算与原始字节透传顺序，避免某个分支漏标 unknown 或漏写响应体。
	fail := func(reason string, cause error) {
		// 失败分支先结束计量状态，再写出上游原始字节；后续写入失败不再改变终态。
		w.markUnknown(reason, cause)
		// 即使无法解析 Usage，也把上游已完整读取的原始 JSON 原样交给客户端，避免吞掉模型响应。
		w.writeFinalBody(body)
	}
	// 上游未干净读到 EOF、存在读错误/下游短写或调用上下文取消（客户端断开或租约丢失）都说明调用
	// 没有完整结束，不能按 completed 计费；客户端仍在等待且尚无下游写失败时由 writeTerminalError
	// 返回 502（租约失效为 503）。
	if w.readErr != nil || !w.readEOF || w.writeErr != nil || w.settlement.ctx().Err() != nil {
		cause := w.readErr
		if cause == nil {
			// 没有上游读错误时退而记录调用上下文取消原因（租约丢失或客户端断开）。
			cause = w.settlement.ctx().Err()
		}
		// 必须先把租约状态固定下来：markUnknown 会释放租约并取消调用上下文，
		// 之后检查只能得到 canceled，导致健康租约的上游中断被误报为 503。
		leaseUnavailable := w.settlement.ctx().Err() != nil
		// 缓冲正文可能不完整，禁止进入正常 Usage 归一化与 completed 结算。
		w.markUnknown("upstream response interrupted", cause)
		if w.writeErr == nil {
			// 只在尚未发生下游写失败时补发错误页；已污染或已部分写出的响应不能再安全写 502/503。
			w.writeTerminalError("upstream response interrupted", leaseUnavailable)
		}
		return
	}
	if encoding := strings.TrimSpace(w.Header().Get("Content-Encoding")); encoding != "" && !strings.EqualFold(encoding, "identity") {
		// 非 identity 的压缩正文无法直接 json.Unmarshal；不尝试解压（可能未知编码或解压炸弹），按 unknown 原样透传。
		fail("compressed response cannot be parsed", nil)
		return
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(body, &fields); err != nil || fields == nil {
		// 顶层必须是 JSON 对象：语法错误、数组/标量或字面量 null（解码到 map 得到 nil 且 err==nil）都走 unknown。
		fail("invalid JSON response", err)
		return
	}
	completion, err := ResolveCompletionUsage(fields, w.settlement.Facts.InputTokens)
	if err != nil {
		// 无合法 Provider Usage 且输出估算也失败时无法给出可信 usage，标 unknown 并保持原始响应。
		fail("usage unavailable", nil)
		return
	}
	encodedUsage, err := json.Marshal(completion.Payload)
	if err != nil {
		// 两个来源的 Payload 都来自可编码的 JSON 值，正常不会失败；防御性转 unknown，避免写出不一致 usage。
		fail("usage unavailable", nil)
		return
	}
	// 无论上游原本缺少、非法还是合法 usage，都写回本次结算所依据的归一化/估算 payload。
	fields["usage"] = encodedUsage
	encoded, err := json.Marshal(fields)
	if err != nil {
		// 重编码整个对象会压缩空白并可能调整键顺序以写回新 usage；编码失败时退回原始正文并记 unknown。
		fail("usage unavailable", nil)
		return
	}
	body = encoded
	// 在 Complete 前按最终状态码、候选头与归一化后的正文构建可选重放快照；非重放条件返回 nil。
	captured := w.settlement.CaptureReplay(w.status, w.Header().Get("Content-Type"), w.Header(), body)
	// 先写库再写响应：写库成功时，客户端拿到最终响应后立刻查询不会看到仍是 pending 的行；失败由 Complete 尽力转 unknown 兜底，若兜底也失败则留待租约过期后由后台回收收尾，响应仍照常写出。
	w.settlement.Complete(completion.Result, captured)
	// 此时结算已先于响应完成；此处写响应失败无法回退终态，只能记录 writeErr 保持写出器状态一致。
	w.writeFinalBody(body)
}

// finishSSE 只在传输读结束后判断流是否完成：Provider Usage 优先；只有干净完整、
// 解析可信的流才允许用估算输出，其余情况一律记为 unknown。
// 调用前 Write 已把成功写出的字节喂给 w.sse 且 w.sse 非 nil；本函数不写响应体，
// 由 Finish 随后同步收尾头。副作用是持久化 completed/unknown 并停止租约。
func (w *ResponseWriter) finishSSE() {
	// EOF 处冲刷最后一条无换行行/未完事件；尾部非法或超限会留下 lastEventInvalid，阻止后续估算采信。
	w.sse.end()
	usage := w.sse.usage
	// 只有上游干净 EOF、下游无写失败、调用上下文未取消且尾部事件有效时才正常终结；任一异常都禁止估算。
	normal := w.readErr == nil && w.readEOF && w.writeErr == nil && w.settlement.ctx().Err() == nil && !usage.terminalInvalid()
	if !normal {
		cause := w.readErr
		if cause == nil {
			// 没有上游读错误时记录调用上下文取消原因（租约丢失或客户端断开）。
			cause = w.settlement.ctx().Err()
		}
		if cause == nil {
			// 无具体 error 时按解析器状态细分原因：超限优先于尾部非法，其余（下游写失败/未达 EOF）用泛化文案。
			reason := "stream interrupted or incomplete"
			if w.sse.eventOverflow {
				// 超限丢弃过字节是首要根因，即使后续状态看似合法也不能采信估算，独立原因便于排查。
				reason = "SSE parser buffer limit exceeded"
			} else if usage.terminalInvalid() {
				// 无超限但尾部无效，通常是流在未闭合事件内断开或最后一条 JSON/choices 非法。
				reason = "stream ended with invalid or incomplete event data"
			}
			w.markUnknown(reason, nil)
		} else {
			// 有具体传输/上下文错误时带 cause 记录日志；reason 保持稳定短文本，便于日志聚合。
			w.markUnknown("stream interrupted", cause)
		}
		return
	}
	if usage.providerUsage != nil {
		// normal 通过后优先采信已提取的合法 Provider Usage；该分支不检查 invalidEvents 或输出溢出，渠道统计优先于估算。
		// SSE 不保存重放快照，因此 Response 传 nil；Complete 会先持久化 completed 再停止租约。
		w.settlement.Complete(*usage.providerUsage, nil)
		return
	}
	if usage.estimationUnreliable || usage.invalidEvents || usage.output.overflow {
		// 没有 Provider Usage 才允许估算；超限丢弃、任意非法事件或输出预算溢出都会使估算失真，必须 unknown。
		w.markUnknown("stream output cannot be reliably estimated", nil)
		return
	}
	output, err := usage.output.estimate()
	if err != nil {
		// estimate 在输出累加器 overflow 或工具调用规范 JSON 编码失败时返回错误；兜底转 unknown，不开具估算 completed。
		w.markUnknown("estimate output usage failed", err)
		return
	}
	// 输入采用请求预检时的同一份 ContextFacts 快照；输出来自有界流式累加器，推理文本仍计入输出估算，但 cached_tokens/reasoning_tokens 明细字段固定为 0。
	result := EstimatedUsage(int64(w.settlement.Facts.InputTokens), int64(output))
	// 以 estimated 来源持久化 completed；响应正文已实时转发完毕，此处只更新计量终态并停止租约。
	w.settlement.Complete(result, nil)
}

// writeFinalBody 提交缓冲的上游响应，并在可选 JSON Usage 归一化后重算 Content-Length。
// 仅用于 modeBuffer 尚未提交最终状态码前的成功或解析失败分支；若客户端请求已取消或已有写失败则直接返回。
// body 是最终要写出的字节（已归一化的 JSON 或失败时保留的上游原始正文）；不返回错误，写出错误与短写
// 记录到 writeErr；实际写出后状态码与响应头即已提交，不能再改发错误页。
func (w *ResponseWriter) writeFinalBody(body []byte) {
	if w.settlement.RequestCtx.Err() != nil || w.writeErr != nil {
		// 客户端已断开或先前写失败时放弃提交缓冲响应，避免向已断开连接写错误体或重复提交；
		// 这里检查原始请求上下文而非调用上下文，因为后者在终态结算/租约停止后必然已被取消。
		return
	}
	// 归一化/估算后可能重写正文，旧上游 Content-Length 已不匹配；按实际写出的 body 长度重算。
	w.header.Set("Content-Length", strconv.Itoa(len(body)))
	// 到最终正文确定时才合并候选头并写状态；中途错误路径得以在此之前改发 502/503。
	w.commitHeader()
	w.underlying.WriteHeader(w.status)
	n, err := w.underlying.Write(body)
	if err != nil {
		// body 是一次写出，底层可能部分写入或失败；记录 writeErr 维护状态，但响应已开始无法回滚。
		w.writeErr = err
	} else if n != len(body) {
		// 短写无错误同样视为 ErrShortWrite；此时 completed/unknown 已落库，不再尝试补救或重试。
		w.writeErr = io.ErrShortWrite
	}
}

// writeTerminalError 仅用于尚未写出任何缓冲响应字节时返回非流式中断错误。
// 客户端仍在等待且租约已失效时返回 503，其余上游失败返回 502；
// 写出前恢复构造时网关基线头表，丢弃上游 2xx 可能带来的 Cookie、缓存等头。
// 客户端自己取消时不写响应，避免向已断开连接提交错误体。
// message 是 502 时返回的客户端提示；leaseUnavailable 为 true 时改用固定 503 文案且忽略 message。
// 本函数不设置 wroteHeader，调用前必须确保尚未向底层提交最终状态码，否则会重复写头。
func (w *ResponseWriter) writeTerminalError(message string, leaseUnavailable bool) {
	if w.settlement.RequestCtx.Err() != nil {
		// 用原始客户端请求上下文判断连接是否仍在等待；调用上下文在租约丢失或终态后也会取消。
		return
	}
	status, bodyMessage := http.StatusBadGateway, message
	if leaseUnavailable {
		// 租约失效改为固定 503 文案，避免把内部计量存储状态或租约细节暴露给客户端。
		status, bodyMessage = http.StatusServiceUnavailable, "usage state unavailable"
	}
	// 错误响应可能发生在模式选择后但底层尚未提交头；先丢弃候选上游头并恢复网关头，
	// 防止上游 Set-Cookie、缓存、长度、压缩等无关头随错误响应透出。
	w.restoreBaseHeader()
	// 复用统一 OpenAI 错误体并设置 Content-Type/Content-Length；其内部忽略正文写失败，此时已无补救路径。
	response.OpenAIError(w.underlying, status, bodyMessage, "")
}

// CaptureReplay 只在调用满足持久化重放条件时构建响应快照；
// 非重放路径跳过正文与响应头复制，避免每个成功响应都产生无用副本。
// status/contentType 取最终准备写出的值，header 只读取白名单安全头，body 为最终正文副本；
// 返回 nil 表示不持久化快照。调用前 Recorder 必须可用；本方法无副作用，不写库。
func (s *CallSettlement) CaptureReplay(status int, contentType string, header http.Header, body []byte) *model.ReplayResponse {
	if !s.Recorder.allowsReplay(s.Call, status, len(body)) {
		// 是否重放由 UsageRecorder 统一判定（带 Call-ID、非流式、2xx、正文非空且不超上限）；不满足直接跳过复制。
		return nil
	}
	// 只保存白名单安全头与字符串化正文；Content-Type 单独存字段，长度由 WriteReplay 按当前正文重建。
	return &model.ReplayResponse{
		Status:      status,
		ContentType: contentType,
		Headers:     captureReplayHeaders(header),
		Body:        string(body),
	}
}

// WriteReplay 用原始状态码与安全响应头写出已保存的非流式响应。
// 请求关联头由中间件提前设置，上下文事实由调用方包装的 ContextFacts 写出器在 2xx 时写入，
// 重放路径无需重复实现响应头规则。
// writer 与 replay 必须非 nil，且调用时尚未写出该请求的响应头；本函数跳过快照中的长度/分帧头，
// 按当前正文长度重算 Content-Length，返回正文 Write 的错误（头与状态码写操作没有错误返回值）。
func WriteReplay(writer http.ResponseWriter, replay *Replay) error {
	// 逐项 Set 白名单响应头；不清空 Header，保留中间件已设置的请求 ID/CORS 等基线头。
	for name, value := range replay.Headers {
		if strings.EqualFold(name, "Content-Length") || strings.EqualFold(name, "Transfer-Encoding") {
			// 不信任快照里的长度与分帧头：按当前正文重算，避免旧值造成截断或非法分帧。
			continue
		}
		writer.Header().Set(name, value)
	}
	if replay.ContentType != "" {
		// ContentType 与通用 Headers 分开存储；为空时不写入，保留写出器现状并由 net/http 自行决定默认类型。
		writer.Header().Set("Content-Type", replay.ContentType)
	}
	// 按当前正文长度设置 Content-Length，再提交状态与正文，保证头在 WriteHeader 前完整就绪。
	writer.Header().Set("Content-Length", strconv.Itoa(len(replay.Body)))
	writer.WriteHeader(replay.Status)
	_, err := writer.Write([]byte(replay.Body))
	// 只返回正文写出错误；此时状态与头已提交，调用方只能记录日志，不能重试上游或再写错误页。
	return err
}

// captureReplayHeaders 只为可重放的非流式响应保存安全且有意义的响应头；Content-Type
// 由 ReplayResponse.ContentType 单独保存，请求 ID、CORS、日期和 hop-by-hop 头不落库。
// 仅读取固定白名单、合并同名多值并跳过超过 4KiB 的值；不修改输入 header，始终返回新 map。
func captureReplayHeaders(header http.Header) map[string]string {
	// 新建 map 复制白名单头，切断与上游 Header 的引用，保证快照可安全持久化。
	out := make(map[string]string)
	// 固定白名单只保留四个可安全重放且对客户端有意义的头；Set-Cookie、Server、Date、CORS、
	// 请求 ID 与 hop-by-hop 头绝不落库，避免泄露上游凭据/环境信息或被陈旧头污染。
	for _, name := range []string{"Cache-Control", "Content-Disposition", "ETag", "Last-Modified"} {
		if values := header.Values(name); len(values) > 0 {
			value := strings.Join(values, ", ")
			if len(value) <= maxReplayHeaderJSON {
				// 同名多值合并为逗号分隔字符串，超长值整项跳过而非截断，避免损坏 ETag/缓存语义并限制体积。
				out[name] = value
			}
		}
	}
	return out
}
