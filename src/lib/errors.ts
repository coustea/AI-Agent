// errors.ts 基于后端 error_code 映射运行错误卡片文案，并统一转换 HTTP 与网络异常。
import { ApiError } from "@/lib/api";

export interface RunErrorPresentation {
  title: string;
  tag: string;
  description: string;
  tone: "warning" | "destructive";
}

interface RunErrorMeta {
  title: string;
  tag: string;
  hint: string;
  tone: "warning" | "destructive";
}

const HAS_CJK_RE = /[\u4e00-\u9fff]/;

const DEFAULT_RUN_ERROR_META: RunErrorMeta = {
  title: "回答生成中断",
  tag: "运行失败",
  hint: "已保留当前会话内容，请点击继续执行或重新生成。",
  tone: "destructive",
};

const RUN_ERROR_META: Record<string, RunErrorMeta> = {
  context_overflow: {
    title: "对话内容超出上下文限制",
    tag: "上下文过长",
    hint: "请精简当前提问、移除过大的附件，或新建会话后继续。",
    tone: "warning",
  },
  call_limit: {
    title: "已达到本轮执行上限",
    tag: "步骤已达上限",
    hint: "已有成果已保留在工作区，可继续发送指令完成剩余任务。",
    tone: "warning",
  },
  recursion_limit: {
    title: "已达到本轮执行上限",
    tag: "步骤已达上限",
    hint: "已有成果已保留在工作区，可点击继续执行。",
    tone: "warning",
  },
  output_truncated: {
    title: "单次回答达到长度上限",
    tag: "输出受限",
    hint: "请缩小本次需求范围，或回复「继续」补全剩余内容。",
    tone: "warning",
  },
  rate_limit: {
    title: "模型正在限流",
    tag: "请求过多",
    hint: "当前请求过于频繁，请稍等片刻后再继续，或切换到其他可用模型。",
    tone: "warning",
  },
  timeout: {
    title: "模型响应超时",
    tag: "请求超时",
    hint: "可以点击继续执行保留已有进度，或重新生成这一轮回答。",
    tone: "warning",
  },
  model_error: {
    title: "当前所选模型不可用",
    tag: "模型不可用",
    hint: "请在输入框右下角切换为其他可用模型后再试。",
    tone: "warning",
  },
  auth_error: {
    title: "模型调用被拒绝",
    tag: "鉴权失败",
    hint: "模型渠道拒绝了本次请求，请稍后重试或联系管理员检查模型配置。",
    tone: "destructive",
  },
  service_interrupted: {
    title: "服务重启导致回答中断",
    tag: "任务中断",
    hint: "已保留当前会话内容，可以点击继续执行或重新生成。",
    tone: "warning",
  },
  protocol_error: {
    title: "模型返回了异常结果",
    tag: "响应异常",
    hint: "请重新生成本轮回答，或切换到其他可用模型。",
    tone: "destructive",
  },
  upstream_unavailable: {
    title: "模型服务暂时不可用",
    tag: "连接异常",
    hint: "服务可能正在波动，请稍后重试或切换到其他可用模型。",
    tone: "destructive",
  },
  empty_response: {
    title: "本轮未能生成有效回答",
    tag: "无有效输出",
    hint: "请点击重新生成，或稍微调整提问后再试。",
    tone: "warning",
  },
  internal_error: DEFAULT_RUN_ERROR_META,
};

/** 直接按后端 error_code 查表生成错误卡片展示信息，零正则反解析。 */
export function describeRunError(
  errorCode?: string,
  message?: string,
): RunErrorPresentation {
  const meta = (errorCode && RUN_ERROR_META[errorCode]) || DEFAULT_RUN_ERROR_META;
  const cleaned = (message ?? "").trim();
  const description = cleaned && HAS_CJK_RE.test(cleaned) ? cleaned : meta.hint;
  return {
    title: meta.title,
    tag: meta.tag,
    description,
    tone: meta.tone,
  };
}

function statusFallbackMessage(status: number, fallback: string): string {
  if (status === 401) return "登录状态已过期，请重新登录";
  if (status === 403) return "没有权限执行此操作";
  if (status === 404) return "请求的资源不存在";
  if (status === 409) return "当前操作存在冲突，请稍后重试";
  if (status === 413) return "上传的文件过大，请压缩后重试";
  if (status === 429) return "请求过于频繁，请稍后再试";
  if (status === 502 || status === 503 || status === 504) return "服务暂时不可用，请稍后重试";
  if (status >= 500) return "服务开小差了，请稍后重试";
  return fallback;
}

/** 将 HTTP、网络与前端异常统一转换为可直接展示的中文单行提示。 */
export function formatUserError(
  error: unknown,
  fallback = "操作失败，请稍后重试",
): string {
  if (error instanceof ApiError) {
    const msg = error.message.trim();
    if (msg && HAS_CJK_RE.test(msg)) return msg;
    return statusFallbackMessage(error.status, fallback);
  }
  if (error instanceof TypeError) {
    return "网络连接失败，请检查网络或服务状态后重试";
  }
  const raw =
    error instanceof Error
      ? error.message.trim()
      : typeof error === "string"
        ? error.trim()
        : "";
  if (raw && HAS_CJK_RE.test(raw)) return raw;
  return fallback;
}

/** 生成后台会话失败时的简短单行提示文案。 */
export function formatRunToastError(
  errorCode?: string,
  conversationTitle?: string,
): string {
  const { title } = describeRunError(errorCode);
  return conversationTitle ? `「${conversationTitle}」${title}` : title;
}
