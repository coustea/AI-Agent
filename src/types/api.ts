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

export interface LearnerProfileUpdatePayload {
  background: string;
  learning_goal: string;
  proficiency_level: ProficiencyLevel;
  learning_style: LearningStyle;
  preferred_languages: string[];
  weak_points: string[];
  memory_notes: string;
}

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

export interface Conversation {
  id: string;
  title: string;
  context_tokens: number;
  context_window: number;
  context_breakdown?: ContextBreakdown | null;
  created_at: string;
  updated_at: string;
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

export interface AgentRun {
  id: string;
  conversation_id: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled" | "interrupted";
  error: string;
  created_at: string;
}

export type InputContentBlock =
  | { type: "text"; text: string }
  | { type: "image" | "file"; attachment_id: string };

export type MessageContentBlock =
  | { type: "text"; text: string }
  | { type: "image" | "file"; attachment_id: string; attachment: AttachmentBrief };

export type StartRunPayload =
  | { action: "send"; content: InputContentBlock[]; enable_thinking?: boolean }
  | { action: "regenerate"; enable_thinking?: boolean };

export type MessageTimelineEvent =
  | { name: "message"; data: MessageEventData }
  | { name: "progress"; data: ProgressEventData };

export interface Message {
  id: number;
  role: "user" | "assistant" | string;
  content: MessageContentBlock[];
  status: RunStatus;
  tokens?: number;
  usage?: UsageEventData["cumulative_usage"];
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
  id?: string;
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

export interface ThinkingEventData {
  text: string;
  reset?: boolean;
  call_id?: string;
}

export interface ErrorEventData {
  message: string;
  retryable?: boolean;
}

export interface ProgressEventData {
  type: "progress";
  agent: string;
  call_id: string;
  phase: "model" | "tool" | "prepare" | "summary";
  parent_call_id?: string | null;
  step?: number;
  attempt?: number;
  args?: Record<string, unknown>;
  result?: string;
  name: string;
  state: "running" | "completed" | "failed" | "cancelled";
  elapsed_ms: number;
  startedAt?: number;
}

export interface ContextEventData {
  context_tokens: number;
  context_window: number;
  context_breakdown?: ContextBreakdown | null;
}

export interface UsageEventData {
  call_id: string;
  agent: string;
  usage: Record<string, unknown>;
  cumulative_usage: {
    input_tokens: number | null;
    output_tokens: number | null;
    total_tokens: number | null;
    complete?: boolean;
  };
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
  usage_complete?: boolean;
  thinking_ms?: number;
  cached_tokens?: number;
  model_calls?: number;
  peak_concurrency?: number;
  tool_calls?: string[];
}

export interface ToolStep {
  callId: string;
  name: string;
  args?: Record<string, unknown>;
  result?: string;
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

export interface ChatMessageItem extends Omit<Message, "content" | "events" | "status"> {
  content: string;
  attachments?: AttachmentBrief[];
  status: RunStatus | "streaming";
  clientId: string;
  blocks?: MessageBlock[];
  errorMessage?: string;
  retryable?: boolean;
  elapsedMs?: number;
  cachedTokens?: number;
  modelCalls?: number;
  localOnly?: boolean;
  progress?: Record<string, ProgressEventData>;
}
