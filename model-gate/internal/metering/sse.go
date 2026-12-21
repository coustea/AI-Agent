// sse.go 属于 metering 包，包含有界的 SSE 事件解析器与输出 Usage 观察器。
// 解析器只消费 response.go 中已经转发给客户端的字节完成分帧，观察器只消费完整事件负载解析
// Usage/输出（归一化复用 normalize.go，输出估算复用 output.go）；两者都不写出、改写或延迟
// 任何数据帧，最终是否采信 Usage 由 response.go 的 finishSSE 结合传输 EOF 判定。
package metering

import (
	"bytes"
	"encoding/json"
	"strings"
)

const (
	// 单行/单事件大小有上限；超限后仍继续转发，但会丢弃当前事件全部 data（含其中的 provider usage）；
	// 若 EOF 前没有空行闭合 overflow 事件，end 会置尾部非法，finishSSE 连此前收集的 provider Usage 一起判 unknown。
	// maxSSELineBytes 限制单行字节缓冲；maxSSEEventBytes 限制单事件所有 data 行拼接后的总负载（含连接 LF）。
	maxSSELineBytes  = 4 << 20
	maxSSEEventBytes = 4 << 20
)

// sseParser 是有界的 SSE 事件分帧器，只处理换行、事件分隔符、缓冲上限与 EOF，
// 不解析 JSON 业务负载。字节必须由调用方按实际转发给客户端的顺序喂入，事件可跨任意分片。
// 收到 [DONE] 后停止消费后续字节；最终是否完成仍由 ResponseWriter 结合传输干净 EOF 判定。
type sseParser struct {
	// line 累积当前尚未遇到换行符的行字节；data 累积当前事件所有 data 行的值（以 LF 连接）。
	line []byte
	data []byte

	// hasData 区分“收到过 data 字段（即使值为空）”与“当前事件只有注释/未知字段”。
	// skipLF 配合 CR 处理 CRLF：CR 换行后吞掉紧随的 LF，避免把同一行拆成两个换行。
	// skipLine 表示正在丢弃一条超长行的剩余字节，直到下一个换行符；此时事件仍处于 overflow 状态。
	// done 表示已收到 [DONE] 终止事件，后续输入不再参与解析，但仍由调用方转发给客户端。
	hasData  bool
	skipLF   bool
	skipLine bool
	done     bool

	// eventOverflow 表示当前事件超出内存上限，丢弃到其空行分隔符后恢复解析。
	// 此时输出估算不可靠，但后续合法的 provider usage 事件仍可信。
	eventOverflow bool
	usage         *streamUsage
}

// streamUsage 消费解析器派发的完整 SSE 事件负载，负责 Provider Usage、输出累计与
// 事件可靠性状态；它不处理行分帧或网络写出。每个流响应独立实例，非并发安全。
type streamUsage struct {
	// estimationUnreliable 表示曾有事件或行因超限被丢弃，输出估算不可信。
	// validEvents 统计成功解码为 JSON 对象的非空事件数；为 0 时整条流无法确认任何计量事实。
	// invalidEvents 记录任意事件 JSON/choices 结构非法，历史错误会永久阻止无 Provider Usage 时的估算。
	// lastEventInvalid 表示当前尾部事件非法或 EOF 截断未闭合；可被后续合法事件/空负载 data 事件/[DONE] 边界清除。
	// providerUsage 保存最近一次合法 provider Usage；遇到后续非法 usage 会被清空，避免沿用过期统计。
	// output 是有界流式输出累加器；任何超限或非法事件都会由 finishSSE 阻止估算。
	estimationUnreliable bool
	validEvents          int
	invalidEvents        bool
	lastEventInvalid     bool
	providerUsage        *UsageResult
	output               *outputAccumulator
}

// newSSEParser 只为真正的 SSE 响应创建解析器及其负载观察器。
// 每次响应独立创建，不复用缓冲或累计状态，避免跨请求计量污染。
func newSSEParser() *sseParser {
	// 初始化观察器是必须的：consume/finishLine 会直接访问 p.usage，且需要累计流状态。
	return &sseParser{usage: newStreamUsage()}
}

// newStreamUsage 创建单个流响应的 Usage 观察状态与有界输出累加器。
// 输出的字节预算由 newOutputAccumulator 独立初始化，确保单条流内存有界且互不影响。
func newStreamUsage() *streamUsage {
	// output 必须与流响应一一对应，不能共享累加器，否则多个响应的输出与 overflow 状态会相互污染。
	return &streamUsage{output: newOutputAccumulator()}
}

// consume 按已转发的字节块推进 SSE 状态机；支持 LF、CRLF、CR 换行，事件可跨多个分片。
// chunk 必须是实际写出的原始字节切片，可包含任意分片边界和多个事件；方法不保留 chunk 引用，
// 只在内部 line/data 缓冲中累积。无返回值，解析问题通过内部 usage 状态记录；遇到 [DONE] 后
// 后续字节被忽略但仍由调用方负责转发。非并发安全。
func (p *sseParser) consume(chunk []byte) {
	if p.done {
		// [DONE] 已终止当前事件语义；后续仍会转发给客户端的尾随字节不再参与解析，避免污染 Usage。
		return
	}
	// 逐字节推进而非假设分片对齐行/事件边界，任意网络分块都能得到同一解析结果。
	for _, b := range chunk {
		if p.done {
			// finishLine/dispatch 可能在本块中途遇到 [DONE]，必须立刻停止处理同一块的剩余字节。
			return
		}
		// 上一行以 CR 结束时吞掉紧邻的一个 LF，使 CRLF 只产生一个行边界；若后一个字节不是 LF，
		// 则按普通字节继续处理，兼容单独 CR 换行。
		if p.skipLF {
			p.skipLF = false
			if b == '\n' {
				continue
			}
		}
		if b == '\n' || b == '\r' {
			// LF 与 CR 都结束当前行；CR 额外标记跳过可能的配对 LF，同时兼容 CRLF 与旧式 CR 流。
			if b == '\r' {
				p.skipLF = true
			}
			if p.skipLine {
				// 丢弃完超长行；事件仍保持 overflow，等待空行分隔符。
				p.skipLine = false
				continue
			}
			p.finishLine()
			continue
		}
		if p.skipLine {
			// 超长行尚未到行尾：继续丢弃剩余字节，直到换行符才解除 skipLine 并在空行处重置 overflow。
			continue
		}
		if len(p.line) >= maxSSELineBytes {
			// 在追加前检查上限：再追加当前字节就会超过 maxSSELineBytes 时，丢弃整行并进入 overflow，缓冲永不超过上限。
			// 丢弃超长行并跳到下一个分隔符；原始字节在解析前已转发。
			p.line = p.line[:0]
			p.overflowEvent()
			p.skipLine = true
			continue
		}
		// 未超限才追加当前字节；line 通过切片复用底层容量，降低分片流的逐字节分配成本。
		p.line = append(p.line, b)
	}
}

// finishLine 把空行当作事件分隔符，否则只保留 Usage 需要的 "data" 字段，忽略未知字段。
// 它消费 p.line 中的一条完整行并重置缓冲；支持冒号分割、可选单空格前缀、多行 data 以 LF 拼接，
// 同时维护事件 data 总负载上限与 overflow 状态（单行上限由 consume 在追加前检查）。
// 不解析 JSON，也不解释 data 之外的字段业务语义。
func (p *sseParser) finishLine() {
	// 转成 string 会复制当前行，因此可立即重设 p.line 长度并继续复用底层数组，后续解析不会覆盖本行内容。
	line := string(p.line)
	p.line = p.line[:0]
	if line == "" {
		// 空行是 SSE 事件边界：正常事件在此派发；若此前发生 overflow，则只重置事件状态、丢弃不可靠负载。
		if p.eventOverflow {
			// 空行结束不可靠事件，从下一个事件恢复解析，而不是放弃整条流。
			p.eventOverflow = false
			// 必须清空残留 data/hasData，否则后续事件的负载会与超限片段拼接。
			p.data = p.data[:0]
			p.hasData = false
			return
		}
		// 正常空行边界派发完整事件；是否真正消费负载由 dispatch 内的 hasData 决定。
		p.dispatch()
		return
	}
	if p.eventOverflow {
		// 当前事件已标记 overflow 后，其后续字段行全部丢弃，直到空行把事件边界闭合。
		return
	}
	if strings.HasPrefix(line, ":") {
		// 冒号开头是 SSE 注释行，不参与事件负载，直接忽略。
		return
	}
	// 协议按首个冒号拆分字段名和值；没有冒号时整行作为字段名、值为空（如裸 "data" 行）。
	field, value, hasColon := strings.Cut(line, ":")
	if !hasColon {
		value = ""
	}
	// 只剥离规范允许的一个前导空格，保留其余空白，避免误删 data 负载中的有效空格。
	// SSE 只允许冒号后最多一个可选空格。
	value = strings.TrimPrefix(value, " ")
	if field != "data" {
		// 只消费 data 负载；event、id、retry 与未知字段不参与 Usage/输出估算，直接忽略。
		return
	}
	if p.hasData {
		// 多条 data 行按 SSE 规范以单个 LF 连接；上限判断把该分隔符计入，避免多行累计突破 maxSSEEventBytes。
		if len(p.data)+1+len(value) > maxSSEEventBytes {
			p.overflowEvent()
			return
		}
		p.data = append(p.data, '\n')
	} else if len(value) > maxSSEEventBytes {
		// 首条 data 行也要在追加前检查上限，防止单个超大值直接突破事件预算。
		p.overflowEvent()
		return
	}
	p.data = append(p.data, value...)
	// 只有成功写入才置 hasData=true；空 data 行（data:）同样算收到负载，dispatch 时作为合法空事件清除尾部非法标记。
	p.hasData = true
}

// dispatch 在完整事件边界把负载交给 Usage 观察器；空负载与 [DONE] 在这里结束当前事件语义。
// 只有 p.hasData 时才产生作用；payload 直接复用 p.data 底层数组，必须在重置后同步消费完毕，
// 不能保存引用或异步处理，否则后续 append 会覆盖本事件数据。trim 后为空的事件不进入 JSON 解析、
// 不增加 validEvents，但会清除尾部非法标记；[DONE] 会把 done 置 true 并清除尾部非法标记。
func (p *sseParser) dispatch() {
	if !p.hasData {
		// 没有 data 字段的事件（只有注释/event 等）不是可消费负载，不派发也不改变观察器状态。
		return
	}
	// payload 复用 p.data 底层数组；下面立即同步消费，禁止异步保存引用，否则下一次 append 会覆盖本事件字节。
	payload := p.data
	// 先清空当前事件状态以便下一个事件复用缓冲；payload 仍保留原长度供本次同步解析。
	p.data = p.data[:0]
	p.hasData = false
	// 去除前后空白后再识别空负载与 [DONE]；SSE data 允许保留缩进，JSON 解析本身也接受空白。
	trimmed := bytes.TrimSpace(payload)
	if len(trimmed) == 0 {
		// 非空事件但负载仅空白：按合法空事件清除尾部非法标记，不调用 JSON 解析，也不增加 validEvents。
		p.usage.clearLastEventInvalid()
		return
	}
	if bytes.Equal(trimmed, []byte("[DONE]")) {
		// [DONE] 是 OpenAI SSE 终止标记；设置 done 后后续字节不再解析，并清除此前尾部非法状态以允许采信已收集的 Usage。
		p.done = true
		p.usage.clearLastEventInvalid()
		return
	}
	// 其余负载都按 JSON 业务事件处理；非法 JSON/choices 由观察器记录为不可靠，不中断已转发的流。
	p.usage.consumePayload(trimmed)
}

// overflowEvent 标记当前事件不可靠并丢弃其部分数据；空行分隔符会清除 eventOverflow，
// 让后续事件（尤其最后的 provider usage 块）正常解析。
// 调用前提是当前行或事件超出上限；它会清空当前 data/hasData，但保留此前已收集的 provider Usage，
// 并永久设置 estimationUnreliable 阻止输出估算。
func (p *sseParser) overflowEvent() {
	// 发生超限丢弃后输出估算永久不可信，但该标志不阻止后续合法 provider Usage 成为 completed 依据。
	p.usage.markUnreliable()
	// 标记当前事件处于丢弃模式，直到遇到空行分隔符才恢复解析；期间数据行全部忽略。
	p.eventOverflow = true
	// 丢弃已拼接的部分 payload，避免把截断 data 当完整 JSON 交给观察器。
	p.data = p.data[:0]
	p.hasData = false
}

// end 在 EOF 时冲刷最后一条没有换行的行/事件。最后一行是完整 JSON 时照常处理；
// 不完整 JSON 记为协议错误，使本次调用终态为 unknown。
// 调用前提是响应体复制已结束，用于结算 EOF 前尚未闭合的尾部；若已收到 [DONE] 则直接返回，
// 不重放已完成事件。不返回错误，问题通过 usage.invalidateLastEvent 与 eventOverflow 留在观察器中，
// 由 finishSSE 判 unknown。完整 JSON 仍会校验 choices；非法 JSON/choices 或超限尾部会留下尾部非法状态。
func (p *sseParser) end() {
	if p.done {
		// 已收到 [DONE] 即停止解析，尾随行/事件不再影响 Usage 或尾部状态；正常 EOF 仍由调用方检查 readEOF。
		return
	}
	if p.skipLine {
		// 流在超长行/事件中途结束，且没有空行确认事件边界，属于非法尾部。
		p.usage.invalidateLastEvent()
		// 保留 overflow 标志，让 finishSSE 能把错误归类为 SSE 解析缓冲超限而不是普通尾部非法。
		p.eventOverflow = true
		return
	}
	// 最后一行网络数据可能没有换行，但按 EOF 约定仍是一行；先处理它再派发缓冲数据。
	if len(p.line) > 0 {
		p.finishLine()
	}
	if p.hasData && !p.eventOverflow {
		// EOF 等价于事件结束边界：没有空行分隔符的完整最后事件仍要派发；overflow 事件则绝不能派发截断数据。
		p.dispatch()
	}
	if p.eventOverflow {
		// EOF 前没有事件分隔符，留下未确认的超限事件。
		// 必须置 lastEventInvalid：finishSSE 先检查 terminalInvalid，即使此前收到合法 provider Usage 也会判 unknown。
		p.usage.invalidateLastEvent()
	}
}

// consumePayload 解析一个完整 SSE 数据事件：记录事件合法性、提取 Provider Usage
// 并累计流式 choices；非法 JSON 或 choices 不中断转发，但会标记 invalidEvents 与尾部非法，
// 前者阻止无 Provider Usage 时的估算，后者若未被后续合法事件/[DONE]/空负载 data 事件清除会使终态变 unknown。
// payload 必须是已 trim、非空且不是 [DONE] 的原始事件数据；在本次调用内同步消费，不保留切片引用。
func (u *streamUsage) consumePayload(payload []byte) {
	var chunk map[string]json.RawMessage
	if err := json.Unmarshal(payload, &chunk); err != nil || chunk == nil {
		// 顶层必须是 JSON 对象：语法错误、数组/标量或 null 都判非法；null 解码到 map 会得到 nil 且 err==nil。
		// 非法负载同时破坏估算可信度与尾部合法性；只有后续合法事件/[DONE]/空负载 data 事件能清除 lastEventInvalid。
		u.invalidEvents = true
		u.lastEventInvalid = true
		return
	}
	// 成功解析为 JSON 对象才计有效事件并清除旧尾部非法标记；空负载/[DONE] 不经过这里，也不增加 validEvents。
	u.validEvents++
	u.lastEventInvalid = false
	if rawUsage, ok := chunk["usage"]; ok && !isJSONNull(rawUsage) {
		// 只有 usage 字段存在且非字面量 null 才更新；显式 null 分片跳过，不能覆盖此前已提取的合法统计。
		if _, result, ok := NormalizeProviderUsage(rawUsage); ok {
			// 归一化成功才覆盖保存值；NormalizeProviderUsage 内校验非负整数、总和溢出并截断子项，结果可信。
			u.providerUsage = &result
		} else {
			// 非法 provider Usage 清空先前合法值，避免沿用可能过期的统计；之后若流正常结束且估算可信，会退回输出估算。
			// 非法 provider Usage 不可信；若流正常结束且没有其它合法 usage 块，则用估算。
			u.providerUsage = nil
		}
	}
	if rawChoices, ok := chunk["choices"]; ok && !isJSONNull(rawChoices) {
		// 同样跳过显式 null 的 choices；流式模式传 streaming=true，让 addChoices 读取 delta 并按 index 合并分片。
		if err := u.output.addChoices(rawChoices, true); err != nil {
			// choices 结构非法时与非法 JSON 一样记不可靠/尾部非法，但不返回中断；已转发的帧不会因此被取消。
			u.invalidEvents = true
			u.lastEventInvalid = true
			return
		}
	}
}

// markUnreliable 标记流中存在因缓冲超限而丢弃的事件，输出估算不可信。
// 该标志只阻止最终估算，不会清空已收集的合法 providerUsage。
func (u *streamUsage) markUnreliable() {
	// 置位后不再复位：一个流中只要丢弃过超限数据，后续累计的输出就不能冒充完整输出。
	u.estimationUnreliable = true
}

// clearLastEventInvalid 记录当前边界事件没有造成尾部协议错误。
// 由空 data 事件与 [DONE] 的 dispatch 分支调用；只清除尾部非法标记，不会抹去历史 invalidEvents 或 estimationUnreliable。
func (u *streamUsage) clearLastEventInvalid() {
	// 只清尾部标记：此前非法事件累计的 invalidEvents 仍会阻止无 provider usage 时的估算。
	u.lastEventInvalid = false
}

// invalidateLastEvent 标记 EOF 时留下无法确认的事件尾部。
// 用于超长行/事件在 EOF 处截断且没有空行闭合的情况；仅置尾部非法，finishSSE 会据此拒绝整条流。
func (u *streamUsage) invalidateLastEvent() {
	// 保留已有 validEvents/providerUsage 不动，但 terminalInvalid 会让 finishSSE 在采信前直接判 unknown。
	u.lastEventInvalid = true
}

// terminalInvalid 判断流结束时是否处于不可信状态（无论此前是否收到 usage 块）。
// 返回 true 表示尾部事件非法/截断未闭合，或整条流没有任何成功解析的非空 JSON 对象事件；
// 纯函数不改状态，必须在 end() 之后、finishSSE 结算前调用。
func (u *streamUsage) terminalInvalid() bool {
	// 两个条件任一成立都禁止采信任何 provider/估算 Usage：没有有效事件意味着空流或全损坏，尾部非法意味着最后事件未正常结束。
	return u.lastEventInvalid || u.validEvents == 0
}
