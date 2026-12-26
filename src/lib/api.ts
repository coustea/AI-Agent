// api.ts 统一封装后端鉴权请求、SSE/二进制下载与附件摘要查重上传边界。
import type {
  ApiEnvelope,
  Attachment,
  Conversation,
  KnowledgeCollection,
  KnowledgeDocument,
  KnowledgeOverview,
  KnowledgeSearchHit,
  LearnerProfileResponse,
  LoginResp,
  Message,
  ModelCatalog,
  User,
  WorkspaceFile,
  AgentRun,
  StartRunPayload,
} from "@/types/api";

const TOKEN_STORAGE_KEY = "mentorly_auth_token";

export class ApiError extends Error {
  status: number;
  code: number;
  requestId: string | null;

  constructor(
    status: number,
    code: number,
    message: string,
    requestId: string | null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

let onUnauthorizedCallback: (() => void) | null = null;

export function setUnauthorizedHandler(fn: (() => void) | null): void {
  onUnauthorizedCallback = fn;
}

export function notifyUnauthorized(): void {
  onUnauthorizedCallback?.();
}

export function getAuthToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setAuthToken(token: string | null): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // 浏览器禁用本地存储时仅维持内存会话
  }
}

export function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = { ...extra };
  const token = getAuthToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

export async function parseErrorResponse(res: Response): Promise<ApiError> {
  let code = res.status * 100;
  let message = res.statusText || "请求失败";
  try {
    const body = (await res.json()) as Partial<ApiEnvelope<unknown>>;
    if (typeof body.code === "number") code = body.code;
    if (typeof body.message === "string" && body.message.trim()) {
      message = body.message;
    }
  } catch {
    // 非 JSON 错误体保留 HTTP 状态文本
  }
  return new ApiError(res.status, code, message, res.headers.get("X-Request-ID"));
}

async function requestJson<T>(
  url: string,
  init: RequestInit = {},
  options: { auth?: boolean; notifyUnauthorized?: boolean } = {},
): Promise<T> {
  const { auth = true, notifyUnauthorized = true } = options;
  const headers = new Headers(init.headers);
  if (auth) {
    const token = getAuthToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
  }
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const res = await fetch(url, { ...init, headers });
  if (res.status === 401 && notifyUnauthorized) {
    onUnauthorizedCallback?.();
  }
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }

  const env = (await res.json()) as ApiEnvelope<T>;
  if (env.code !== 0) {
    throw new ApiError(res.status, env.code, env.message || "业务处理失败", res.headers.get("X-Request-ID"));
  }
  return env.data as T;
}

/** 统一携带鉴权头并处理 401 自动登出通知的二进制/文本下载请求。 */
async function fetchAuthenticated(url: string, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(url, { headers: authHeaders(), signal });
  if (res.status === 401) {
    onUnauthorizedCallback?.();
  }
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  return res;
}

export async function fetchAuthenticatedBlob(url: string, signal?: AbortSignal): Promise<Blob> {
  return (await fetchAuthenticated(url, signal)).blob();
}

export async function fetchAuthenticatedText(url: string, signal?: AbortSignal): Promise<string> {
  return (await fetchAuthenticated(url, signal)).text();
}

/** 在浏览器支持 Web Crypto 时计算文件 SHA-256 十六进制摘要，供上传前查重复用。 */
async function computeFileSha256(file: File): Promise<string | null> {
  if (!globalThis.crypto?.subtle) return null;
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export const api = {
  register(payload: { username: string; email: string; password: string }) {
    return requestJson<LoginResp>(
      "/api/v1/auth/register",
      { method: "POST", body: JSON.stringify(payload) },
      { auth: false, notifyUnauthorized: false },
    );
  },

  login(payload: { email: string; password: string }) {
    return requestJson<LoginResp>(
      "/api/v1/auth/login",
      { method: "POST", body: JSON.stringify(payload) },
      { auth: false, notifyUnauthorized: false },
    );
  },

  profile(signal?: AbortSignal) {
    return requestJson<User>("/api/v1/profile", { signal });
  },

  getLearnerProfile(signal?: AbortSignal) {
    return requestJson<LearnerProfileResponse>("/api/v1/learner-profile", { signal });
  },

  listConversations(limit = 50) {
    return requestJson<Conversation[]>(`/api/v1/conversations?limit=${limit}`);
  },

  createConversation() {
    return requestJson<Conversation>("/api/v1/conversations", { method: "POST" });
  },

  renameConversation(id: string, title: string) {
    return requestJson<{ ok: boolean }>(`/api/v1/conversations/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
  },

  deleteConversation(id: string) {
    return requestJson<{ ok: boolean }>(`/api/v1/conversations/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  },

  listMessages(conversationId: string, signal?: AbortSignal) {
    return requestJson<Message[]>(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}/messages`,
      { signal },
    );
  },

  getConversationContext(conversationId: string, signal?: AbortSignal) {
    return requestJson<import("@/types/api").ContextUsageSnapshot>(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}/context`,
      { signal },
    );
  },

  listModels(signal?: AbortSignal) {
    return requestJson<ModelCatalog>("/api/v1/models", { signal });
  },

  selectModel(model: string) {
    return requestJson<{ current: string }>("/api/v1/models/select", {
      method: "POST",
      body: JSON.stringify({ model }),
    });
  },

  /** 计算摘要并查询会话内可复用附件；只读查询，不向工作区写入文件。 */
  async lookupAttachment(conversationId: string, file: File): Promise<Attachment | null> {
    const sha256 = await computeFileSha256(file);
    if (!sha256) {
      throw new Error("浏览器无法计算文件摘要，请通过 HTTPS 或 localhost 访问");
    }
    const found = await requestJson<{ attachment: Attachment | null }>("/api/v1/attachments/lookup", {
      method: "POST",
      body: JSON.stringify({ conversation_id: conversationId, sha256 }),
    });
    return found.attachment;
  },

  /** 上传附件字节；调用方须已完成复用查询与限额准入，避免产生超限孤儿文件。 */
  uploadAttachment(conversationId: string, file: File, turnId?: number): Promise<Attachment> {
    const form = new FormData();
    form.append("conversation_id", conversationId);
    if (turnId !== undefined) form.append("turn_id", String(turnId));
    form.append("file", file);
    return requestJson<Attachment>("/api/v1/attachments", {
      method: "POST",
      body: form,
    });
  },

  listOutputs(conversationId: string, signal?: AbortSignal) {
    return requestJson<WorkspaceFile[]>(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}/outputs`,
      { signal },
    );
  },

  startRun(conversationId: string, payload: StartRunPayload) {
    return requestJson<AgentRun>(`/api/v1/conversations/${encodeURIComponent(conversationId)}/runs`, {
      method: "POST", body: JSON.stringify(payload),
    });
  },

  cancelRun(runId: string) {
    return requestJson<AgentRun>(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
  },

  listKnowledgeBases(signal?: AbortSignal) {
    return requestJson<KnowledgeOverview>("/api/v1/knowledge-bases", { signal });
  },

  createKnowledgeBase(payload: { name: string; description?: string }) {
    return requestJson<KnowledgeCollection>("/api/v1/knowledge-bases", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  deleteKnowledgeBase(collectionId: string) {
    return requestJson<{ ok: boolean }>(
      `/api/v1/knowledge-bases/${encodeURIComponent(collectionId)}`,
      { method: "DELETE" },
    );
  },

  listKnowledgeDocuments(collectionId: string, signal?: AbortSignal) {
    return requestJson<KnowledgeDocument[]>(
      `/api/v1/knowledge-bases/${encodeURIComponent(collectionId)}/documents`,
      { signal },
    );
  },

  uploadKnowledgeDocument(collectionId: string, file: File): Promise<KnowledgeDocument> {
    const form = new FormData();
    form.append("file", file);
    return requestJson<KnowledgeDocument>(
      `/api/v1/knowledge-bases/${encodeURIComponent(collectionId)}/documents`,
      { method: "POST", body: form },
    );
  },

  deleteKnowledgeDocument(collectionId: string, documentId: string) {
    return requestJson<{ ok: boolean }>(
      `/api/v1/knowledge-bases/${encodeURIComponent(collectionId)}/documents/${encodeURIComponent(documentId)}`,
      { method: "DELETE" },
    );
  },

  searchKnowledgeBases(payload: { query: string; collection_id?: string; limit?: number }) {
    return requestJson<KnowledgeSearchHit[]>("/api/v1/knowledge-bases/search", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
};
