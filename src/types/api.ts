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

export type ProficiencyLevel = "beginner" | "intermediate" | "advanced";
export type LearningStyle = "code_first" | "theory_first" | "example_driven" | "socratic";

export interface LearnerProfile {
  user_id: string;
  background: string;
  learning_goal: string;
  proficiency_level: ProficiencyLevel;
  learning_style: LearningStyle;
  preferred_languages: string[];
  weak_points: string[];
  memory_notes: string;
  updated_at: string;
}

export type LearnerProfileUpdatePayload = Omit<LearnerProfile, "user_id" | "updated_at">;

export interface LoginResp {
  token: string;
  user: User;
}

export interface ContextBreakdown {
  system: number;
  tools: number;
  summary: number;
  user: number;
  assistant: number;
  tool_results: number;
}

export type RunAction = "send" | "regenerate" | "resume";

export interface ActiveRunBrief {
  id: string;
  status: "queued" | "running";
  action: RunAction;
  created_at: string;
}

export interface Conversation {
  id: string;
  title: string;
  context_tokens: number;
  context_window: number;
  context_breakdown?: ContextBreakdown | null;
  active_run?: ActiveRunBrief | null;
  created_at: string;
  updated_at: string;
}

/** ModelGate 返回的可切换模型及厂商信息（不包含 Provider 连接配置）。 */
export interface ModelOption {
  model: string;
  provider: string;
  context_window: number;
  max_output_tokens: number;
  input_budget: number;
  supports_vision: boolean;
  supports_tools: boolean;
  supports_thinking: boolean;
}

export interface ModelCatalog {
  models: ModelOption[];
  current: string;
}

export interface AttachmentBrief {
  id: string;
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

type RunStatus = "running" | "completed" | "failed" | "cancelled";
type AnyRunStatus = RunStatus | "queued" | "interrupted";

export interface AgentRun {
  id: string;
  conversation_id: string;
  user_message_id?: number | null;
  assistant_message_id?: number | null;
  status: AnyRunStatus;
  action: RunAction;
  enable_thinking?: boolean;
  error: string;
  /** 整轮 Run 累计 Usage（ModelGate RunUsage 查询结果）；网关不可用时为 null。 */
  usage?: RunUsage | null;
  elapsed_ms?: number;
  thinking_ms?: number;
  created_at: string;
  finished_at?: string | null;
}

export interface UserRunStatusEvent {
  conversation_id: string;
  run_id: string;
  status: AnyRunStatus;
  action: RunAction;
  created_at: string;
  title?: string;
  error: string;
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

export type StartRunPayload =
  | { action: "send"; content: InputContentBlock[]; enable_thinking?: boolean }
  | { action: "regenerate"; enable_thinking?: boolean }
  | { action: "resume"; enable_thinking?: boolean };

type MessageTimelineEvent =
  | { name: "message"; data: MessageEventData }
  | { name: "progress"; data: ProgressEventData };

export type UsageSource = "provider" | "estimated" | "mixed" | "unknown";

/** ModelGate 按 run_id 聚合的 Run 累计 Usage 契约；Mentorly 不本地累计或持久化。 */
export interface RunUsage {
  /** 已结束调用次数（completed + unknown）。 */
  model_calls: number | null;
  pending_calls?: number | null;
  unknown_calls?: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  cached_tokens?: number | null;
  complete?: boolean;
  usage_source?: UsageSource | string | null;
}

export interface Message {
  id: number;
  role: "user" | "assistant";
  content: MessageContentBlock[];
  status: RunStatus | "interrupted";
  /**
   * 所属 Run 的累计 Usage（ModelGate RunUsage），仅运行绑定的唯一最终助手消息填充一次；
   * 用户消息与中间消息不携带，网关查询失败时为空。
   */
  usage?: RunUsage | null;
  elapsed_ms?: number;
  events: MessageTimelineEvent[];
  run_id?: string | null;
  error?: string;
  created_at: string;
}

export interface WorkspaceFile {
  name: string;
  path: string;
  size: number;
  modified_at: string;
  download_url: string;
}

export interface PreviewableFile {
  name: string;
  path?: string;
  size: number;
  download_url: string;
}

export interface MessageEventData {
  text: string;
  reset?: boolean;
  call_id?: string;
}

export type ThinkingEventData = MessageEventData;

export interface ErrorEventData {
  message: string;
  retryable?: boolean;
}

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
  phase: "model" | "tool" | "prepare" | "summary";
  parent_call_id?: string | null;
  step?: number;
  attempt?: number;
  attempts?: number;
  before_tokens?: number;
  after_tokens?: number;
  summary?: string;
  args?: Record<string, unknown>;
  result?: string;
  detail?: string;
  sources?: KnowledgeSource[];
  name: string;
  state: "running" | "completed" | "failed" | "cancelled";
  heartbeat?: boolean;
  elapsed_ms: number;
  startedAt?: number;
}

export interface ContextEventData {
  context_tokens: number;
  context_window: number;
  context_breakdown?: ContextBreakdown | null;
  estimated?: boolean;
}

export interface UsageEventData {
  call_id: string;
  agent: string;
  /** ModelGate 按 run_id 聚合的 Run 累计 Usage。 */
  usage: RunUsage;
}

export interface DoneEventData {
  message_id: number;
  status: RunStatus;
  elapsed_ms: number;
  context_tokens: number;
  context_window: number;
  context_breakdown?: ContextBreakdown | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  total_tokens?: number | null;
  usage_source?: string | null;
  usage_complete?: boolean;
  pending_calls?: number | null;
  unknown_calls?: number | null;
  thinking_ms?: number;
  cached_tokens?: number | null;
  model_calls?: number | null;
  peak_concurrency?: number;
  tool_calls?: string[] | null;
}

export interface ToolStep {
  callId: string;
  name: string;
  args?: Record<string, unknown>;
  result?: string;
  sources?: KnowledgeSource[];
  startedAt?: number;
  elapsedMs?: number;
  agent: string;
  parentCallId?: string | null;
  status: RunStatus;
}

export type MessageBlock =
  | { type: "compaction"; progress: ProgressEventData }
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

export interface ChatMessageItem extends Omit<Message, "content" | "events" | "status"> {
  content: string;
  contentBlocks?: MessageContentBlock[];
  status: Message["status"] | "streaming";
  clientId: string;
  blocks?: MessageBlock[];
  errorMessage?: string;
  elapsedMs?: number;
  localOnly?: boolean;
  progress?: Record<string, ProgressEventData>;
}
