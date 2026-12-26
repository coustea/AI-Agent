// api.ts 定义前端与后端 HTTP/SSE 接口共享的数据传输类型。
export interface ApiEnvelope<T> {
  code: number;
  message: string;
  data?: T;
}

export interface User {
  id: string;
  username: string;
  email: string;
}

export type ProfileNodeStatus = "mastered" | "learning" | "weak";
export type ProfileEdgeRelation = "prerequisite" | "related" | "contrasts";

export interface ProfileGraphNode {
  id: string;
  label: string;
  status: ProfileNodeStatus;
  is_current_focus: boolean;
  note: string;
}

export interface ProfileGraphEdge {
  id: string;
  source: string;
  target: string;
  relation: ProfileEdgeRelation;
}

export interface LearnerProfileGraph {
  nodes: ProfileGraphNode[];
  edges: ProfileGraphEdge[];
}

export interface LearnerProfile {
  summary: string;
  learning_goals: string[];
  background: string;
  explanation_preferences: string[];
  preferred_languages: string[];
  graph: LearnerProfileGraph;
  updated_at: string;
}

export interface LearnerProfileResponse {
  profile: LearnerProfile | null;
}

export interface LoginResp {
  token: string;
  user: User;
  /** 仅注册成功时一次性返回默认 API Key 明文；登录响应不返回。 */
  default_api_key?: string | null;
}

export type RunAction = "send" | "regenerate" | "resume";

export interface ActiveRunBrief {
  id: string;
  turn_id: number;
  status: "queued" | "running";
  action: RunAction;
  created_at: string;
}

export interface Conversation {
  id: string;
  title: string;
  active_run?: ActiveRunBrief | null;
  created_at: string;
  updated_at: string;
}

/** ModelGate 目录中的回答模型及网关归一后的能力。 */
export interface ModelOption {
  id: string;
  owned_by: string;
  vision: boolean;
  context_window: number;
  max_output_tokens: number;
  input_budget: number;
}

/** 按语义分桶的输入 Token 构成（由 ModelGate 计算）。 */
export interface ContextBreakdown {
  system: number;
  tools: number;
  summary: number;
  user: number;
  assistant: number;
  tool_results: number;
}

/** 主 Agent 会话上下文占用快照（来自 ModelGate 响应头或无状态估算接口）。 */
export interface ContextUsageSnapshot {
  model?: string;
  input_tokens: number;
  input_budget: number;
  context_window: number;
  exceeds?: boolean;
  breakdown?: ContextBreakdown | null;
  clear_tools_ratio?: number;
  summarize_ratio?: number;
  compacted?: boolean;
}

export interface ModelCatalog {
  data: ModelOption[];
  current: string;
}

export interface AttachmentBrief {
  id: string;
  turn_id: number;
  filename: string;
  kind: string;
  mime: string;
  size: number;
  download_url: string;
}

export interface Attachment extends AttachmentBrief {
  text_length?: number;
  extract_error?: string;
}

export type RunStatus = "running" | "completed" | "failed" | "cancelled";
type AnyRunStatus = RunStatus | "queued" | "interrupted";

export interface AgentRun {
  id: string;
  conversation_id: string;
  turn_id: number;
  status: AnyRunStatus;
  action: RunAction;
  error: string;
  error_code?: string;
  created_at: string;
  finished_at?: string | null;
}

export interface UserRunStatusEvent {
  conversation_id: string;
  run_id: string;
  turn_id: number;
  status: AnyRunStatus;
  action: RunAction;
  created_at: string;
  error: string;
  error_code?: string;
}

export interface UserRunSnapshotEvent {
  runs: UserRunStatusEvent[];
}

export type InputContentBlock =
  | { type: "text"; text: string }
  | { type: "image" | "file"; attachment_id: string };

export type ComposerDraftBlock =
  | { id: string; type: "text"; text: string }
  | { id: string; type: "image" | "file"; attachment: Attachment };

export type MessageContentBlock =
  | { type: "text"; text: string }
  | { type: "image" | "file"; attachment_id: string; attachment: AttachmentBrief };

export type ReasoningEffort = "low" | "high" | "max";
export type ReasoningMode = "off" | ReasoningEffort;

export type StartRunPayload =
  | { action: "send"; content: InputContentBlock[]; reasoning: ReasoningMode; turn_id?: number }
  | { action: "regenerate"; reasoning: ReasoningMode; turn_id: number }
  | { action: "resume"; reasoning: ReasoningMode; turn_id: number };

export interface MessageAttachmentRef {
  block_index: number;
  text_offset: number;
  attachment: AttachmentBrief;
}

export interface ToolCallRecord {
  id: string;
  name: string;
  args?: Record<string, unknown>;
  type?: string;
}

/** 后端 MessageResp 的原始事实行；tool 行只用于历史工具账本重建。 */
export interface Message {
  id: number;
  turn_id: number;
  role: "user" | "assistant" | "tool";
  content: string;
  /** 仅用于前端回看展示的思考文本，后端不会回传给 LLM。 */
  thinking?: string;
  attachments: MessageAttachmentRef[];
  tool_calls: ToolCallRecord[];
  tool_call_id: string;
  tool_name: string;
  status: RunStatus | "interrupted";
  run_id: string;
  run_error?: string;
  run_error_code?: string;
  created_at: string;
}

export interface WorkspaceFile {
  name: string;
  size: number;
  modified_at: string;
  download_url: string;
}

export interface PreviewableFile {
  name: string;
  size: number;
  download_url: string;
}

export interface MessageEventData {
  text: string;
  call_id?: string;
}

export type ThinkingEventData = MessageEventData;

interface KnowledgeSource {
  title: string;
  heading: string;
  url: string;
  license: string;
  source_type?: "public" | "personal";
  collection_name?: string;
}

export interface KnowledgeCollection {
  id: string;
  name: string;
  description: string;
  doc_count: number;
  total_bytes: number;
  created_at: string;
  updated_at: string;
}

export interface KnowledgeOverview {
  collections: KnowledgeCollection[];
  total_docs: number;
  total_bytes: number;
}

export interface KnowledgeDocument {
  id: string;
  collection_id: string;
  filename: string;
  ext: string;
  size: number;
  chunk_count: number;
  status: "indexing" | "ready" | "failed";
  error: string;
  error_code?: string;
  created_at: string;
  updated_at: string;
}

export interface KnowledgeSearchHit {
  collection_id: string;
  collection_name: string;
  document_id: string;
  filename: string;
  heading: string;
  body: string;
  score: number;
}

export interface ProgressEventData {
  type: "progress";
  agent: string;
  call_id: string;
  phase: "model" | "tool";
  parent_call_id?: string | null;
  args?: Record<string, unknown>;
  result?: string;
  exit_code?: number;
  sources?: KnowledgeSource[];
  name: string;
  state: "running" | "completed" | "failed" | "cancelled";
  elapsed_ms: number;
  startedAt?: number;
}

/** 单次运行事件流的唯一终态帧；不含已移除的 done/usage/context 兼容字段。 */
export interface RunEndEventData {
  status?: RunStatus | "interrupted";
  error?: string;
  error_code?: string;
}

export interface ToolStep {
  callId: string;
  name: string;
  args?: Record<string, unknown>;
  result?: string;
  exitCode?: number;
  sources?: KnowledgeSource[];
  startedAt?: number;
  elapsedMs?: number;
  agent: string;
  parentCallId?: string | null;
  status: RunStatus;
}

export type MessageBlock =
  | {
      type: "thinking";
      callId?: string;
      text: string;
      startedAt?: number;
      elapsedMs?: number;
      streaming?: boolean;
    }
  | { type: "text"; text: string; callId?: string }
  | { type: "tools"; steps: ToolStep[] };

export interface ChatMessageItem {
  id: number;
  turn_id: number;
  role: "user" | "assistant";
  content: string;
  contentBlocks?: MessageContentBlock[];
  status: RunStatus | "interrupted" | "streaming";
  clientId: string;
  blocks?: MessageBlock[];
  errorMessage?: string;
  errorCode?: string;
  localOnly?: boolean;
  progress?: Record<string, ProgressEventData>;
  run_id?: string | null;
  created_at: string;
}
