import { consumeResumableRun, RunReplayExpiredError, RunStreamHttpError, RunStreamInterruptedError } from "./sse";

export class ServiceRestartingError extends Error {}
export class SessionRunConflictError extends Error {}

async function checkServiceAvailability(response: Response) {
  if (response.status !== 503) return;
  const payload = await response.clone().json().catch(() => null);
  if (payload?.code === "service_restarting") {
    throw new ServiceRestartingError("服务正在更新，请稍后重试。");
  }
}
// frontend/src/api/client.ts
export type PasswordLoginPayload = {
  username: string;
  password: string;
};

export type CurrentUserProfile = {
  user_id: number;
  account_id: string;
  username?: string | null;
  full_name: string;
  email?: string | null;
  role: "system_admin" | "user";
  provider: string;
  managed_platform_ids: number[];
  managed_platform_count: number;
  can_manage_system: boolean;
  can_manage_platforms: boolean;
};

export type OAuthProviderConfig = {
  provider_key: string;
  display_name: string;
  authorize_url_template: string;
};

export type PlatformCreatePayload = {
  platform_key: string;
  display_name: string;
  host_type?: "embedded" | "standalone";
  description: string;
  owner_user_id?: number;
};

export type PlatformRuntimeImagePayload = {
  image: string;
};

export type PlatformRuntimeImageSummary = {
  platform_id: number;
  custom_image?: string | null;
  resolved_image: string;
  updated_at?: string | null;
  recycled_runtime_count?: number;
};

export type PlatformRuntimeImageBuildSpec = {
  target_os: string;
  target_arch: string;
  image_format: string;
  shell: string;
  recommended_base: string;
  entrypoint: string;
  expected_workspace_root: string;
  required_directories: string[];
  required_env_vars: string[];
  resource_limits: string[];
  build_steps: string[];
  sample_dockerfile: string;
  notes: string[];
};

export type PlatformRuntimeImageGuide = {
  platform_id: number;
  display_name: string;
  current_image: string;
  build_spec: PlatformRuntimeImageBuildSpec;
};

export type PlatformSandboxProxyPayload = {
  enabled: boolean;
  http_proxy: string;
  https_proxy: string;
  all_proxy: string;
  no_proxy: string;
  inherit_host_proxy: boolean;
};

export type PlatformSandboxProxySummary = {
  platform_id: number;
  enabled: boolean;
  http_proxy: string;
  https_proxy: string;
  all_proxy: string;
  no_proxy: string;
  inherit_host_proxy: boolean;
  updated_at?: string | null;
  recycled_runtime_count?: number;
};

export type PlatformIntegrationGuide = {
  platform_key: string;
  display_name: string;
  bind_api_path: string;
  frontend_script_path: string;
  frontend_script_url: string;
  recommended_mode_id: string;
  prerequisites: string[];
  capabilities: string[];
  placeholders: Array<{
    key: string;
    label: string;
    value: string;
    required: boolean;
    description: string;
  }>;
  notes: string[];
  modes: Array<{
    mode_id: string;
    title: string;
    summary: string;
    access_stage: "quick" | "production";
    identity_scenario: "authenticated_user" | "browser_guest" | "ephemeral";
    use_when: string;
    recommended: boolean;
    backend_requirement: string;
    identity_requirement: string;
    capabilities: string[];
    steps: string[];
    warnings: string[];
    snippets: Array<{
      snippet_id: string;
      title: string;
      language: string;
      summary: string;
      content: string;
    }>;
  }>;
  snippets: {
    frontend: string;
    backend_env: string;
    backend_fastapi: string;
  };
};

export type PlatformAdminRecord = {
  user_id: number;
  full_name: string;
  email?: string | null;
  role: string;
  assigned_at?: string | null;
  is_primary: boolean;
};

export type PlatformRegistrationRequestPayload = {
  platform_key: string;
  display_name: string;
  description: string;
  justification: string;
};

export type PlatformRegistrationReviewPayload = {
  review_comment: string;
};

export type PlatformRegistrationRequestSummary = {
  request_id: number;
  applicant_user_id: number;
  applicant_name: string;
  applicant_email?: string | null;
  platform_key: string;
  display_name: string;
  description: string;
  justification: string;
  status: "pending" | "approved" | "rejected" | "returned" | "cancelled";
  review_comment: string;
  reviewed_by?: number | null;
  reviewed_by_name?: string | null;
  reviewed_at?: string | null;
  approved_platform_id?: number | null;
  created_at: string;
  updated_at: string;
};

export type UserSummary = {
  user_id: number;
  account_id: string;
  username?: string | null;
  full_name: string;
  email?: string | null;
  role: "system_admin" | "user";
  provider: string;
  is_active: boolean;
  last_login_at?: string | null;
  created_at?: string | null;
  managed_platform_ids: number[];
};

export type UserRoleUpdatePayload = {
  role: "system_admin" | "user";
};

export type SystemNetworkAddress = {
  family: "ipv4" | "ipv6";
  address: string;
  prefix_length?: number | null;
  netmask?: string | null;
  broadcast?: string | null;
  scope?: string | null;
  label?: string | null;
  is_loopback: boolean;
  is_private: boolean;
  is_link_local: boolean;
  is_multicast: boolean;
  category: "public" | "private" | "loopback" | "link_local" | "multicast" | "unknown";
};

export type SystemNetworkInterface = {
  name: string;
  display_name?: string | null;
  state: string;
  is_up: boolean;
  mtu?: number | null;
  mac_address?: string | null;
  flags: string[];
  interface_type?: string | null;
  addresses: SystemNetworkAddress[];
};

export type SystemNetworkSnapshot = {
  hostname: string;
  fqdn?: string | null;
  platform: string;
  source: string;
  namespace_scope: "host" | "container" | "unknown";
  scope_note: string;
  collected_at: string;
  summary: {
    interface_count: number;
    up_interface_count: number;
    ipv4_count: number;
    ipv6_count: number;
    public_address_count: number;
  };
  interfaces: SystemNetworkInterface[];
  raw_text?: string | null;
};

export type AddRouteFor80NetworkResult = {
  gateway_ip: string;
  detected_80_prefix_ips: string[];
  command: string;
  stdout: string;
  stderr: string;
  return_code: number;
  namespace_scope: "host" | "container" | "unknown";
};

export type PlatformBaselineFile = {
  name: string;
  relative_path: string;
  section: "skills" | "work" | "logs";
  size: number;
  media_type: string;
};

export type PlatformBaselineBulkImportResult = {
  imported_count: number;
  entries: PlatformBaselineEntry[];
};

export type PlatformBaselineEntry = {
  name: string;
  relative_path: string;
  section: "skills" | "work" | "logs";
  kind: "file" | "directory";
  size: number;
  media_type: string;
};

export type PlatformBaselineSkill = {
  name: string;
  description: string;
  allowed_tools: string[];
  tags: string[];
  relative_path: string;
};

export type PlatformBaselineSummary = {
  platform_key: string;
  files: PlatformBaselineFile[];
  entries: PlatformBaselineEntry[];
  skills: PlatformBaselineSkill[];
};

export type PlatformBaselineFileContent = {
  relative_path: string;
  media_type: string;
  content: string;
  truncated: boolean;
};

export type LlmSamplingParams = {
  context_window?: number | null;
  max_output_tokens?: number | null;
  model_defaults?: string[];
  model_profile?: "auto" | "generic" | "deepseek-thinking" | null;
  deployment_revision?: string | null;
  deployment_profile?: Record<string, unknown> | null;
  stop?: string | string[] | null;
  seed?: number | null;
  parallel_tool_calls?: boolean | null;
  compaction_max_output_tokens?: number | null;
  compaction_max_calls?: number | null;
  stream_usage?: boolean | null;
  native_compaction?: boolean | null;
  reasoning_replay?: "auto" | "disabled" | null;
  reasoning_field?: "reasoning_content" | "reasoning" | null;
  temperature?: number | null;
  frequency_penalty?: number | null;
  presence_penalty?: number | null;
  top_p?: number | null;
  repetition_penalty?: number | null;
  reasoning_effort?: string | null;
};

export type LlmConfigPayload = {
  enabled: boolean;
  provider_kind?: "litellm";
  api_format?: "openai-compatible" | "openai-responses" | "anthropic-messages";
  base_url: string;
  model: string;
  api_key?: string | null;
  clear_api_key?: boolean;
  extra_headers?: Record<string, string>;
  extra_body?: Record<string, unknown>;
  network?: LlmNetworkConfigPayload;
  sampling?: LlmSamplingParams;
};

export type PromptConfigPayload = {
  enabled: boolean;
  system_prompt: string;
};

export type LlmNetworkConfigPayload = {
  enabled: boolean;
  allowed_domains: string[];
  blocked_domains: string[];
  max_search_results: number;
  fetch_timeout_seconds: number;
};

export type LlmNetworkConfigSummary = LlmNetworkConfigPayload;

export type LlmConfigSummary = {
  enabled: boolean;
  provider_kind: string;
  api_format: string;
  base_url: string;
  model: string;
  has_api_key: boolean;
  extra_headers: Record<string, string>;
  extra_body: Record<string, unknown>;
  network: LlmNetworkConfigSummary;
  sampling: LlmSamplingParams;
  updated_at?: string | null;
};

export type ResolvedLlmConfig = LlmConfigSummary & {
  scope: "user" | "platform" | "global";
  reasoning_effort_options: string[];
};

export type PromptConfigSummary = {
  enabled: boolean;
  system_prompt: string;
  updated_at?: string | null;
};

export type WorkspaceRuntimeSummary = {
  workspace_id: string;
  owner_session_id: string;
  owner_conversation_id?: string | null;
  active_command_count?: number;
  conversation_title?: string | null;
  conversation_host_name?: string | null;
  platform_id?: number | null;
  platform_display_name?: string | null;
  owner_user_id?: number | null;
  owner_user_name?: string | null;
  external_user_id?: string | null;
  container_name?: string | null;
  container_id?: string | null;
  image?: string | null;
  status: string;
  generation?: number;
  network_mode?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  last_started_at?: string | null;
  last_used_at?: string | null;
  idle_expires_at?: string | null;
  max_expires_at?: string | null;
  destroyed_at?: string | null;
  destroy_reason?: string | null;
  restart_count?: number;
  workspace_root?: string | null;
  home_root?: string | null;
  metadata?: Record<string, unknown>;
};

export type AuditConversationSummary = {
  conversation_id: string;
  session_id: string;
  title: string;
  host_name: string;
  platform_id?: number | null;
  platform_display_name?: string | null;
  owner_user_id?: number | null;
  owner_user_name?: string | null;
  external_user_id?: string | null;
  external_user_name?: string | null;
  external_org_id?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  last_message_at?: string | null;
  message_count: number;
  conversation_key?: string | null;
};

export type TranscriptAssistantBlock =
  | { id: string; kind: "reasoning"; content: string; started_at?: string | null; ended_at?: string | null; status?: string }
  | { id: string; kind: "content"; finalAnswerId?: string; content: string; status: "streaming" | "done" | "aborted" | "incomplete" }
  | { id: string; kind: "elapsed"; elapsed_ms: number }
  | {
      id: string;
      kind: "runtime_notice";
      eventType: string;
      summary?: string;
      title: string;
      detail?: string;
    }
  | {
      id: string;
      kind: "tool";
      toolName?: string;
      title: string;
      meta: string;
      argumentsText: string;
      outputText: string;
      liveOutputText?: string;
      detailAvailable?: boolean;
      status: "running" | "done" | "aborted";
    };

export type TranscriptChatMessage =
  | {
      id: string;
      role: "system_event";
      title: string;
      detail?: string;
      summary?: string;
      eventType: "runtime_created" | "runtime_recreated" | "context_compacted" | "context_recovered" | "context_warning" | "context_blocked";
      timestamp?: string | null;
    }
  | { id: string; role: "user"; content: string; attached_files?: string[]; timestamp?: string | null }
  | {
      id: string;
      role: "elicitation_response";
      request_id: string;
      title: string;
      summary: string;
      answers: Array<{ id: string; header: string; value: string }>;
      timestamp?: string | null;
    }
  | {
      id: string;
      role: "assistant";
      blocks: TranscriptAssistantBlock[];
      elapsedMs: number | null;
      streaming: boolean;
      runId?: string;
      responseStartedAt?: string | null;
      timestamp?: string | null;
    };

export type TimelineRerunResponse = WorkbenchTranscriptPage & {
  success: boolean;
  rerun_prompt: string;
  source_message_id: string;
  anchor_message_id: string;
  rerun_message_id: string;
  truncated_count: number;
};

export type TimelineForkResponse = {
  success: boolean;
  session_id: string;
  conversation_id: string;
  source_message_id: string;
};

export type ActiveRunSummary = {
  last_seq?: number;
  run_id: string;
  session_id: string;
  status: "running" | "completed";
  started_at: string;
  updated_at: string;
  compaction_stage?: "pruning" | "summarizing" | "finished";
  assistant: {
    id: string;
    role: "assistant";
    blocks: TranscriptAssistantBlock[];
    elapsedMs: number | null;
    streaming: boolean;
    response_started_at?: string | null;
  };
};

export type SubagentRunSummary = {
  subagent_id: string;
  workspace_id?: string | null;
  child_session_id: string;
  latest_run_id: string;
  name: string;
  task: string;
  status: string;
  current_action?: {
    kind: "running" | "thinking" | "tool" | "message" | "completed" | "failed" | "cancelled" | "timed_out" | "destroyed";
    label: string;
  } | null;
  result?: string | null;
  error?: string | null;
  cancel_requested_at?: string | null;
  created_at?: string | null;
  finished_at?: string | null;
  destroyed_at?: string | null;
  user_can_message?: boolean;
};

export type CommittedChatMessage =
  | { id: string; role: "user"; content: string; attached_files?: string[]; timestamp?: string | null }
  | {
      id: string;
      role: "elicitation_response";
      request_id: string;
      title: string;
      summary: string;
      answers: Array<{ id: string; header: string; value: string }>;
    };

export type AuditConversationDetail = {
  session_id: string;
  workspace_id?: string | null;
  conversation_id?: string | null;
  title: string;
  host_name: string;
  message_count: number;
  allow_network: boolean;
  created_at: string;
  transcript?: TranscriptChatMessage[];
  transcript_page?: { total: number; start: number; end: number; has_more: boolean };
  runtime?: WorkspaceRuntimeSummary | null;
  audit: AuditConversationSummary;
};

export type PlatformAuditOverviewItem = {
  platform_id: number;
  platform_key: string;
  display_name: string;
  owner_user_id: number;
  owner_name: string;
  admin_count: number;
  hosted_user_count: number;
  conversation_count: number;
  message_count: number;
  active_runtime_count: number;
  runtime_count: number;
  last_activity_at?: string | null;
};

export type SystemAuditOverview = {
  platform_count: number;
  platforms_with_traffic_count: number;
  hosted_user_count: number;
  internal_user_count: number;
  platform_admin_assignment_count: number;
  pending_registration_request_count: number;
  conversation_count: number;
  message_count: number;
  active_runtime_count: number;
  runtime_count: number;
  platforms: PlatformAuditOverviewItem[];
};

export type AuditTrendPoint = {
  date: string;
  new_users: number;
  new_conversations: number;
  new_messages: number;
  total_users: number;
  total_conversations: number;
  total_messages: number;
};

export type AuditPlatformSeries = {
  platform_id: number;
  display_name: string;
  points: AuditTrendPoint[];
};

export type AuditTrends = {
  points: AuditTrendPoint[];
  platform_series?: AuditPlatformSeries[];
};

export type WorkItemStatus = "pending" | "in_progress" | "completed" | "blocked" | "cancelled";
export type WorkboardStatus = "idle" | "active" | "completed" | "blocked";

export type WorkItem = {
  id: string;
  title: string;
  active_form?: string | null;
  status: WorkItemStatus;
  priority: "low" | "medium" | "high";
  owner: string;
  depends_on: string[];
  blocked_by: string[];
  notes?: string | null;
  source: string;
  evidence_refs: string[];
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
};

export type WorkboardState = {
  session_id: string;
  revision: number;
  status: WorkboardStatus;
  items: WorkItem[];
  updated_at: string;
};

export type WorkboardOperation =
  | {
      op: "add_item";
      id?: string;
      title: string;
      notes?: string | null;
      priority?: "low" | "medium" | "high";
      status?: WorkItemStatus;
      source?: string;
      owner?: string;
    }
  | {
      op: "update_item";
      id: string;
      title?: string;
      notes?: string | null;
      priority?: "low" | "medium" | "high";
      status?: WorkItemStatus;
      source?: string;
      owner?: string;
    }
  | {
      op: "remove_item";
      id: string;
    }
  | {
      op: "reorder_items";
      ordered_ids: string[];
    }
  | {
      op: "replace_all";
      items: Array<Record<string, unknown>>;
    };

export type WorkboardUpdatePayload = {
  items?: Array<Record<string, unknown>>;
  ops?: WorkboardOperation[];
  archive_completed?: boolean;
  status?: WorkboardStatus;
};

export type ElicitationOption = {
  label: string;
  description?: string | null;
};

export type ElicitationQuestion = {
  id: string;
  header: string;
  question: string;
  options: ElicitationOption[];
  multi_select: boolean;
  allow_other: boolean;
  allow_notes: boolean;
};

export type ElicitationAnswer = {
  question_id: string;
  selected_options: string[];
  other_text?: string | null;
  notes?: string | null;
  rendered_answer: string;
};

export type ElicitationRequest = {
  id: string;
  kind: "clarification" | "confirmation" | "decision" | "missing_info" | "approval";
  title: string;
  blocking: boolean;
  source_agent?: string | null;
  related_work_items: string[];
  questions: ElicitationQuestion[];
  preview_text?: string | null;
  status: "pending" | "resolved" | "cancelled" | "expired";
  created_at: string;
  updated_at: string;
  resolved_at?: string | null;
  cancelled_at?: string | null;
  answers: ElicitationAnswer[];
};

export type ElicitationState = {
  session_id: string;
  revision: number;
  pending: ElicitationRequest | null;
  history: ElicitationRequest[];
  updated_at: string;
};

export type ElicitationResponseItem = {
  question_id: string;
  selected_options: string[];
  other_text?: string | null;
  notes?: string | null;
};

const API_BASE = "/api/v1";
const ACCESS_TOKEN_KEY = "aethercore_access_token";

let accessToken = "";

export function loadStoredAccessToken() {
  accessToken = window.localStorage.getItem(ACCESS_TOKEN_KEY) ?? "";
  return accessToken;
}

export function setAccessToken(token: string, persist = true) {
  accessToken = token;
  if (persist) {
    window.localStorage.setItem(ACCESS_TOKEN_KEY, token);
  }
}

export function clearAccessToken() {
  accessToken = "";
  window.localStorage.removeItem(ACCESS_TOKEN_KEY);
}

export function getAccessToken() {
  return accessToken || loadStoredAccessToken();
}

async function apiFetch(input: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers ?? {});
  const token = getAccessToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const response = await fetch(`${API_BASE}${input}`, {
    ...init,
    headers,
  });

  await checkServiceAvailability(response);
  return response;
}

async function readErrorMessage(response: Response, fallback: string) {
  try {
    const payload = await response.json();
    if (payload && typeof payload.detail === "string" && payload.detail.trim()) {
      return payload.detail;
    }
  } catch {
    // Ignore JSON parsing failures and fall back to the generic message.
  }
  return fallback;
}

export async function loginWithPassword(payload: PasswordLoginPayload) {
  const response = await fetch(`${API_BASE}/auth/login/password`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `账号登录失败: ${response.status}`));
  }

  return response.json();
}

export async function loginWithOAuthCallback(providerKey: string, code: string, redirectUri: string) {
  const response = await fetch(`${API_BASE}/auth/login/oauth/${encodeURIComponent(providerKey)}/callback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      code,
      redirect_uri: redirectUri,
    }),
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `OAuth 登录失败: ${response.status}`));
  }

  return response.json();
}

export async function listOAuthProviders() {
  const response = await fetch(`${API_BASE}/auth/oauth/providers`);
  if (!response.ok) {
    throw new Error(`Failed to load OAuth providers: ${response.status}`);
  }
  return response.json();
}

export async function getCurrentUser() {
  const response = await apiFetch("/auth/me");
  if (!response.ok) {
    throw new Error(`获取当前用户失败: ${response.status}`);
  }
  return (await response.json()) as CurrentUserProfile;
}

export async function listPlatforms() {
  const response = await apiFetch("/platforms");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取平台列表失败: ${response.status}`));
  }
  return response.json();
}

export async function getPlatformDetail(platformId: number) {
  const response = await apiFetch(`/platforms/${platformId}`);
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取平台详情失败: ${response.status}`));
  }
  return response.json();
}

export async function createPlatform(payload: PlatformCreatePayload) {
  const response = await apiFetch("/platforms", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`平台注册失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformIntegrationGuide(platformId: number) {
  const response = await apiFetch(`/platforms/${platformId}/integration-guide`);
  if (!response.ok) {
    throw new Error(`获取平台接入教程失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformRuntimeImage(platformId: number) {
  const response = await apiFetch(`/platform-runtime-images/platform/${platformId}`);
  if (!response.ok) {
    throw new Error(`获取平台运行镜像失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformRuntimeImageGuide(platformId: number) {
  const response = await apiFetch(`/platform-runtime-images/platform/${platformId}/guide`);
  if (!response.ok) {
    throw new Error(`获取平台运行镜像构建规范失败: ${response.status}`);
  }
  return response.json();
}

export async function updatePlatformRuntimeImage(platformId: number, payload: PlatformRuntimeImagePayload) {
  const response = await apiFetch(`/platform-runtime-images/platform/${platformId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新平台运行镜像失败: ${response.status}`);
  }
  return response.json();
}

export async function uploadPlatformRuntimeImage(platformId: number, file: File) {
  const formData = new FormData();
  formData.append("image_file", file);
  const response = await apiFetch(`/platform-runtime-images/platform/${platformId}/upload`, {
    method: "POST",
    body: formData,
  });
  if (!response.ok) {
    throw new Error(`上传平台运行镜像失败: ${response.status}`);
  }
  return response.json();
}

export async function deletePlatformRuntimeImage(platformId: number) {
  const response = await apiFetch(`/platform-runtime-images/platform/${platformId}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(`清除平台运行镜像失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformSandboxProxyConfig(platformId: number) {
  const response = await apiFetch(`/platform-sandbox-proxy/platform/${platformId}`);
  if (!response.ok) {
    throw new Error(`获取平台 sandbox 代理配置失败: ${response.status}`);
  }
  return response.json();
}

export async function updatePlatformSandboxProxyConfig(platformId: number, payload: PlatformSandboxProxyPayload) {
  const response = await apiFetch(`/platform-sandbox-proxy/platform/${platformId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新平台 sandbox 代理配置失败: ${response.status}`);
  }
  return response.json();
}

export async function deletePlatformSandboxProxyConfig(platformId: number) {
  const response = await apiFetch(`/platform-sandbox-proxy/platform/${platformId}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(`删除平台 sandbox 代理配置失败: ${response.status}`);
  }
  return response.json();
}

export async function getUserLlmConfig() {
  const response = await apiFetch("/llm/user");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取用户 LLM 配置失败: ${response.status}`));
  }
  return response.json();
}

export async function validateLlmConfigContract(payload: LlmConfigPayload) {
  const response = await apiFetch("/llm/validate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  if (!response.ok) throw new Error(await readErrorMessage(response, `离线协议检查失败: ${response.status}`));
  return response.json() as Promise<{ data: Record<string, unknown> }>;
}

export async function updateUserLlmConfig(payload: LlmConfigPayload) {
  const response = await apiFetch("/llm/user", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `更新用户 LLM 配置失败: ${response.status}`));
  }
  return response.json();
}

export async function deleteUserLlmConfig() {
  const response = await apiFetch("/llm/user", { method: "DELETE" });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `删除用户 LLM 配置失败: ${response.status}`));
  }
  return response.json();
}

export type McpCapability = {
  id: string;
  name: string;
  description: string;
  transport: "stdio" | "streamable_http";
  command?: string[];
  args?: string[];
  url?: string | null;
  enabled: boolean;
  status: string;
  scope: "user" | "platform" | "session";
  auth?: "none" | "oauth";
  oauth_scopes?: string;
  oauth_connected?: boolean;
  has_secrets?: boolean;
  header_names?: string[];
  market_source?: { entry_id: string; version: string; modified?: boolean };
};

export type SessionContextStatus = {
  model: string;
  estimated_tokens: number | null;
  input_budget: number;
  context_window: number;
  output_reserve: number | null;
  budget_source: string;
  last_compaction: { timestamp: string; tokens_before: number; tokens_after: number } | null;
};

export type SessionToolCatalog = {
  revision: number;
  tools: { name: string; source: "built_in" | "host" | "mcp" }[];
};

export async function inspectSession<K extends "context/status" | "tools">(
  sessionId: string, resource: K, signal?: AbortSignal,
): Promise<K extends "tools" ? SessionToolCatalog : SessionContextStatus> {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/${resource}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取会话信息失败"));
  return (await response.json()).data;
}

export type InferenceMetrics = {
  trace_id?: string;
  divergence_reason?: string | null;
  prefix_diverged_at_index?: number | null;
  compaction_triggered?: boolean;
  prompt_tokens?: number;
  completion_tokens?: number;
  cached_tokens?: number;
  created_cache_tokens?: number;
  reasoning_tokens?: number;
  usage_reported?: boolean;
  ttft_ms?: number | null;
  ttft_reasoning_ms?: number | null;
  ttft_content_ms?: number | null;
  tpot_ms?: number | null;
  llm_e2e_ms?: number;
  tool_exec_ms?: number;
  queue_db_overhead_ms?: number;
};

export type InferenceAttempt = {
  cursor: number;
  attempt_id: string;
  run_id: string | null;
  turn_index: number | null;
  model: string | null;
  status: string;
  telemetry: InferenceMetrics;
};

export type InferenceDiagnostics = {
  items: InferenceAttempt[];
  next_before: number | null;
  totals?: { count: number; prompt: number; cached: number;
    samples: number; ttft: number; model: number; tools: number; overhead: number };
};

export async function getInferenceDiagnostics(sessionId: string, before?: number, signal?: AbortSignal, includeSummary = false): Promise<InferenceDiagnostics> {
  const query = new URLSearchParams();
  if (before) query.set("before", String(before));
  if (includeSummary) query.set("include_summary", "true");
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/inference/telemetry?${query}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `HTTP ${response.status}`));
  return (await response.json()).data;
}

export async function listCapabilities(sessionId?: string) {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const response = await apiFetch(`/capabilities${query}`);
  if (!response.ok) throw new Error(await readErrorMessage(response, `获取能力列表失败: ${response.status}`));
  return response.json() as Promise<{ data: { skills: unknown[]; mcp: McpCapability[]; session_skills: unknown[]; preference_namespace: string } }>;
}

export async function listPlatformCapabilities(platformId: number) {
  const response = await apiFetch(`/capabilities/platform/${platformId}`);
  if (!response.ok) throw new Error(await readErrorMessage(response, `获取平台能力失败: ${response.status}`));
  return response.json() as Promise<{ data: { skills: { name: string; description: string; relative_path: string }[]; mcp: McpCapability[] } }>;
}

export async function uploadUserSkill(file: File) {
  const formData = new FormData();
  formData.append("skill_file", file);
  const response = await apiFetch("/capabilities/skills", { method: "POST", body: formData });
  if (!response.ok) throw new Error(await readErrorMessage(response, `保存用户技能失败: ${response.status}`));
  return response.json();
}

export async function deleteUserSkill(name: string) {
  const response = await apiFetch(`/capabilities/skills/${encodeURIComponent(name)}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `删除用户技能失败: ${response.status}`));
  return response.json();
}

export async function deleteSessionSkill(sessionId: string, name: string) {
  const response = await apiFetch(`/agent/skills/${encodeURIComponent(name)}?session_id=${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `删除会话技能失败: ${response.status}`));
  return response.json();
}

export async function deleteMcp(name: string, scope: "user" | "session" | "platform", options: { sessionId?: string; platformId?: number } = {}) {
  const query = new URLSearchParams({ scope }); if (options.sessionId) query.set("session_id", options.sessionId); if (options.platformId) query.set("platform_id", String(options.platformId));
  const response = await apiFetch(`/capabilities/mcp/${encodeURIComponent(name)}?${query}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `删除 MCP 失败: ${response.status}`));
  return response.json();
}

export async function saveUserMcp(payload: Omit<McpCapability, "id" | "status" | "scope" | "enabled"> & { enabled?: boolean }) {
  const response = await apiFetch("/capabilities/mcp", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  if (!response.ok) throw new Error(await readErrorMessage(response, `保存 MCP 配置失败: ${response.status}`));
  return response.json();
}

export async function saveMcp(payload: Record<string, unknown>, scope: "user" | "session" | "platform", options: { sessionId?: string; platformId?: number } = {}) {
  const query = new URLSearchParams({ scope });
  if (options.sessionId) query.set("session_id", options.sessionId);
  if (options.platformId) query.set("platform_id", String(options.platformId));
  const response = await apiFetch(`/capabilities/mcp?${query}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  if (!response.ok) throw new Error(await readErrorMessage(response, `保存 MCP 配置失败: ${response.status}`));
  return response.json();
}

export async function connectMcp(name: string, sessionId: string) {
  const response = await apiFetch(`/capabilities/mcp/${encodeURIComponent(name)}/connect?session_id=${encodeURIComponent(sessionId)}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `连接 MCP 失败: ${response.status}`));
  return response.json();
}

export async function startMcpOAuth(name: string, sessionId: string) {
  const response = await apiFetch(`/capabilities/mcp/${encodeURIComponent(name)}/oauth/start?session_id=${encodeURIComponent(sessionId)}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `发起 OAuth 失败: ${response.status}`));
  return response.json() as Promise<{ data: { authorization_url: string; state: string } }>;
}

export async function revokeMcpOAuth(name: string, sessionId: string) {
  const response = await apiFetch(`/capabilities/mcp/${encodeURIComponent(name)}/oauth?session_id=${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `删除 OAuth 凭据失败: ${response.status}`));
  return response.json();
}

export type ExtensionEntry = { market_scope?: "global" | "platform"; header_names?: string[]; status?: "active" | "unlisted"; maintenance_policy?: "creator_only" | "platform_members"; revision?: number; entry_id: string; kind: "skill" | "mcp"; name: string; description: string; submitter_user_id: number | null; submitter_name: string; submitter_account?: string | null; current_version: string; usage_count: number; updated_at: string };

export type PreviewFile = { path: string; text: string | null; truncated: boolean };
export type CapabilityPreview = {
  files?: { path: string; size: number }[];
  file?: PreviewFile;
  version?: string;
  versions?: { version: string; created_at: string }[];
  submitter_name?: string;
  submitter_account?: string | null;
  allowed_tools?: string[];
  tags?: string[];
  mcp?: { transport: string; auth: string; hostname: string | null; header_names?: string[] };
};

export async function getSkillPreview(sessionId: string, name: string, source: string, filePath?: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ session_id: sessionId, name, source });
  if (filePath) query.set("file_path", filePath);
  const response = await apiFetch(`/agent/skills/preview?${query}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `读取技能失败: ${response.status}`));
  return response.json() as Promise<{ data: CapabilityPreview }>;
}

export async function getExtensionPreview(entryId: string, options: { sessionId?: string; platformId?: number; version: string; filePath?: string }, signal?: AbortSignal) {
  const query = new URLSearchParams({ version: options.version });
  if (options.sessionId) query.set("session_id", options.sessionId);
  if (options.platformId) query.set("platform_id", String(options.platformId));
  if (options.filePath) query.set("file_path", options.filePath);
  const response = await apiFetch(`/extensions/${encodeURIComponent(entryId)}/preview?${query}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `读取拓展失败: ${response.status}`));
  return response.json() as Promise<{ data: CapabilityPreview }>;
}

export async function listExtensions(options: { sessionId?: string; platformId?: number; managed?: boolean; market?: "global" } = {}) {
  const query = new URLSearchParams();
  if (options.sessionId) query.set("session_id", options.sessionId);
  if (options.platformId) query.set("platform_id", String(options.platformId));
  if (options.market) query.set("market", options.market);
  const response = await apiFetch(`/extensions${options.managed ? "/managed" : ""}?${query}`);
  if (!response.ok) throw new Error(await readErrorMessage(response, `获取拓展市场失败: ${response.status}`));
  return response.json() as Promise<{ data: ExtensionEntry[] }>;
}

export async function setExtensionStatus(item: ExtensionEntry, options: { sessionId?: string; platformId?: number; market?: "global" }) {
  const query = new URLSearchParams();
  if (options.sessionId) query.set("session_id", options.sessionId);
  if (options.platformId) query.set("platform_id", String(options.platformId));
  if (options.market) query.set("market", options.market);
  const response = await apiFetch(`/extensions/${encodeURIComponent(item.entry_id)}?${query}`, {
    method: "PATCH", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expected_revision: item.revision, status: item.status === "unlisted" ? "active" : "unlisted" }),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新市场状态失败"));
}

export async function savePersonalSkill(entryId: string, sessionId: string) {
  const query = new URLSearchParams({ session_id: sessionId });
  const response = await apiFetch(`/extensions/${encodeURIComponent(entryId)}/save-personal?${query}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "保存个人技能失败"));
}

export async function resetWorkspaceSkill(entryId: string, sessionId: string) {
  const query = new URLSearchParams({ session_id: sessionId });
  const response = await apiFetch(`/extensions/${encodeURIComponent(entryId)}/reset-workspace?${query}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "恢复工作区技能失败"));
}

export type LocalPlatformSkill = { name: string; description: string; relative_path: string };

export type PresetSkill = { entry_id: string; name: string; version: string; current_version: string; status: string; paused: number; size: number };

export async function getPlatformPresetSkills(platformId: number) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/preset-skills`);
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取预置技能失败"));
  return response.json() as Promise<{ data: { entries: PresetSkill[]; total_size: number; local_entries?: LocalPlatformSkill[] } }>;
}

export async function removePlatformPresetSkill(platformId: number, entryId: string) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/preset-skills/${encodeURIComponent(entryId)}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "移除预置技能失败"));
}

export async function installExtension(entryId: string, scope: "user" | "session" | "platform", options: { sessionId?: string; platformId?: number; version?: string; headers?: Record<string, string> } = {}) {
  const query = new URLSearchParams({ scope });
  if (options.sessionId) query.set("session_id", options.sessionId);
  if (options.platformId) query.set("platform_id", String(options.platformId));
  if (options.version) query.set("version", options.version);
  const response = await apiFetch(`/extensions/${encodeURIComponent(entryId)}/install?${query}`, {
    method: "POST",
    ...(options.headers ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ headers: options.headers }) } : {}),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, `安装拓展失败: ${response.status}`));
  return response.json();
}

export async function publishExtension(payload: { kind: "skill" | "mcp"; name: string; description: string; version: string; artifact: File; sessionId?: string; platformId?: number; maintenancePolicy?: "creator_only" | "platform_members"; market?: "global" }) {
  const form = new FormData();
  form.append("kind", payload.kind); form.append("name", payload.name); form.append("description", payload.description); form.append("version", payload.version); form.append("artifact", payload.artifact);
  form.append("maintenance_policy", payload.maintenancePolicy || "creator_only");
  const query = new URLSearchParams();
  if (payload.sessionId) query.set("session_id", payload.sessionId);
  if (payload.platformId) query.set("platform_id", String(payload.platformId));
  if (payload.market) query.set("market", payload.market);
  const response = await apiFetch(`/extensions?${query}`, { method: "POST", body: form });
  if (!response.ok) throw new Error(await readErrorMessage(response, `发布拓展失败: ${response.status}`));
  return response.json();
}

export async function getPlatformLlmConfig(platformId: number) {
  const response = await apiFetch(`/llm/platform/${platformId}`);
  if (!response.ok) {
    throw new Error(`获取平台 LLM 配置失败: ${response.status}`);
  }
  return response.json();
}

export async function updatePlatformLlmConfig(platformId: number, payload: LlmConfigPayload) {
  const response = await apiFetch(`/llm/platform/${platformId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新平台 LLM 配置失败: ${response.status}`);
  }
  return response.json();
}

export async function deletePlatformLlmConfig(platformId: number) {
  const response = await apiFetch(`/llm/platform/${platformId}`, { method: "DELETE" });
  if (!response.ok) {
    throw new Error(`删除平台 LLM 配置失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformPromptConfig(platformId: number) {
  const response = await apiFetch(`/prompts/platform/${platformId}`);
  if (!response.ok) {
    throw new Error(`获取平台提示词配置失败: ${response.status}`);
  }
  return response.json();
}

export async function updatePlatformPromptConfig(platformId: number, payload: PromptConfigPayload) {
  const response = await apiFetch(`/prompts/platform/${platformId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新平台提示词配置失败: ${response.status}`);
  }
  return response.json();
}

export async function deletePlatformPromptConfig(platformId: number) {
  const response = await apiFetch(`/prompts/platform/${platformId}`, { method: "DELETE" });
  if (!response.ok) {
    throw new Error(`删除平台提示词配置失败: ${response.status}`);
  }
  return response.json();
}

export async function getPlatformBaseline(platformId: number) {
  const response = await apiFetch(`/platforms/${platformId}/baseline`);
  if (!response.ok) {
    throw new Error(`获取平台基线环境失败: ${response.status}`);
  }
  return response.json();
}

export async function uploadPlatformBaselineFile(
  platformId: number,
  targetRelativeDir: string,
  file: File,
) {
  const formData = new FormData();
  formData.append("upload_file", file);
  const response = await apiFetch(
    `/platforms/${platformId}/baseline/files?target_relative_dir=${encodeURIComponent(targetRelativeDir)}`,
    {
      method: "POST",
      body: formData,
    },
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `上传平台基线文件失败: ${response.status}`));
  }
  return response.json();
}

export async function importPlatformBaselineFileTree(
  platformId: number,
  targetRelativeDir: string,
  files: Array<{ file: File; relativePath: string }>,
) {
  const formData = new FormData();
  formData.append("target_relative_dir", targetRelativeDir);
  files.forEach(({ file, relativePath }) => {
    formData.append("upload_files", file);
    formData.append("relative_paths", relativePath);
  });
  const response = await apiFetch(`/platforms/${platformId}/baseline/files/import`, {
    method: "POST",
    body: formData,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `导入平台基线文件夹失败: ${response.status}`));
  }
  return response.json();
}

export async function getPlatformBaselineFileContent(platformId: number, relativePath: string) {
  const response = await apiFetch(
    `/platforms/${platformId}/baseline/files/content?relative_path=${encodeURIComponent(relativePath)}`,
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取平台基线文件内容失败: ${response.status}`));
  }
  return response.json();
}

export async function savePlatformBaselineTextFile(
  platformId: number,
  relativePath: string,
  content: string,
) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/files/text`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      relative_path: relativePath,
      content,
    }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `保存平台基线文件失败: ${response.status}`));
  }
  return response.json();
}

export async function createPlatformBaselineDirectory(platformId: number, relativePath: string) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/directories`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      relative_path: relativePath,
    }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `创建平台基线目录失败: ${response.status}`));
  }
  return response.json();
}

export async function movePlatformBaselinePath(
  platformId: number,
  sourceRelativePath: string,
  targetRelativePath: string,
) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/paths`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      source_relative_path: sourceRelativePath,
      target_relative_path: targetRelativePath,
    }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `更新平台基线路径失败: ${response.status}`));
  }
  return response.json();
}

export async function deletePlatformBaselineFile(platformId: number, relativePath: string) {
  const response = await apiFetch(
    `/platforms/${platformId}/baseline/files?relative_path=${encodeURIComponent(relativePath)}`,
    {
      method: "DELETE",
    },
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `删除平台基线文件失败: ${response.status}`));
  }
  return response.json();
}

export async function downloadPlatformBaselineFile(platformId: number, relativePath: string) {
  const response = await apiFetch(
    `/platforms/${platformId}/baseline/files/download?relative_path=${encodeURIComponent(relativePath)}`,
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `下载平台基线文件失败: ${response.status}`));
  }
  return response.blob();
}

export async function bootstrapAdminSession(sessionId?: string) {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const response = await apiFetch(`/agent/sessions/bootstrap${query}`, {
    method: "POST",
  });

  if (!response.ok) {
    throw new Error(`初始化工作台失败: ${response.status}`);
  }

  return response.json();
}

export async function listConversations() {
  const response = await apiFetch("/agent/sessions");
  if (!response.ok) {
    throw new Error(`获取历史会话失败: ${response.status}`);
  }
  return response.json();
}

export type WorkbenchTranscriptPage = {
  transcript: TranscriptChatMessage[];
  transcript_page: { total: number; start: number; end: number; next_cursor: string | null; revision: number };
};

export async function getSessionSummary(sessionId: string, signal?: AbortSignal) {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}?transcript_limit=40`, { signal });
  if (!response.ok) {
    throw new Error(`获取会话摘要失败: ${response.status}`);
  }
  return response.json();
}

export type PromptMark = { index: number; preview?: string };
type TranscriptRanges = { prompts: number[]; previews: Required<PromptMark>[]; messages: WorkbenchTranscriptPage };

export async function readTranscriptRange<T extends keyof TranscriptRanges>(
  sessionId: string, kind: T, end: number, revision: number, signal: AbortSignal,
): Promise<TranscriptRanges[T]> {
  const path = `/agent/sessions/${encodeURIComponent(sessionId)}/transcript${kind === "messages" ? "" : "/prompts"}`;
  const query = new URLSearchParams({ end: String(end), revision: String(revision) });
  if (kind === "previews") query.set("previews", "true");
  const response = await apiFetch(`${path}?${query}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取历史失败"));
  return (await response.json()).data;
}

export async function readPromptBookmarks(sessionId: string, signal: AbortSignal): Promise<number[]> {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}/bookmarks`, { signal });
  if (!response.ok) throw new Error("书签加载失败");
  return (await response.json()).data;
}

export async function setPromptBookmark(sessionId: string, index: number, revision: number, enabled: boolean) {
  const query = new URLSearchParams({ index: String(index), revision: String(revision), enabled: String(enabled) });
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}/bookmarks?${query}`, { method: "PUT" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "书签保存失败"));
}

export async function getNoticeText(sessionId: string, eventId: string, audit: boolean): Promise<string> {
  const response = await apiFetch(`/${audit ? "admin/conversations" : "agent/sessions"}/${encodeURIComponent(sessionId)}/notices/${encodeURIComponent(eventId)}`);
  if (!response.ok) throw new Error(String(response.status));
  return (await response.json()).data.text;
}

export async function getTranscriptToolDetail(sessionId: string, messageId: string, blockId: string, offset: number, signal: AbortSignal) {
  const path = `/agent/sessions/${encodeURIComponent(sessionId)}/transcript/${encodeURIComponent(messageId)}/tools/${encodeURIComponent(blockId)}`;
  const response = await apiFetch(`${path}?offset=${offset}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取完整工具输出失败"));
  return (await response.json()).data as { text: string; next_offset: number | null };
}

export async function streamRunEvents(
  sessionId: string,
  runId: string,
  onEvent: (event: Record<string, unknown>) => void,
  abortSignal?: AbortSignal,
  afterSeq = 0,
) {
  try {
    await consumeResumableRun(undefined, (id, cursor, signal) => resumeRunBody(sessionId, id, cursor, signal), onEvent,
      { sessionId, runId, afterSeq, signal: abortSignal,
        onTransportStatus: (state) => onEvent({ type: "transport_status", payload: { state } }) });
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      throw error;
    }
    if (error instanceof RunReplayExpiredError) throw error;
    const detail = error instanceof Error && error.message ? error.message : "unknown error";
    throw new Error(`恢复运行订阅失败: ${detail}`);
  }
}

async function resumeRunBody(sessionId: string, runId: string, cursor: number, signal?: AbortSignal) {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/runs/${encodeURIComponent(runId)}/events?after_seq=${cursor}`, { signal });
  if (!response.ok || !response.body) {
    await response.body?.cancel();
    if (response.status === 410) throw new RunReplayExpiredError();
    throw new RunStreamHttpError(response.status);
  }
  return response.body;
}

export async function uploadPlatformBaselineSkill(platformId: number, skillFile: File) {
  const formData = new FormData();
  formData.append("skill_file", skillFile);
  const response = await apiFetch(`/platforms/${platformId}/baseline/skills`, {
    method: "POST",
    body: formData,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `上传平台技能失败: ${response.status}`));
  }
  return response.json();
}

export async function deletePlatformBaselineSkill(platformId: number, name: string) {
  const response = await apiFetch(`/platforms/${platformId}/baseline/skills/${encodeURIComponent(name)}`, { method: "DELETE" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "移除平台技能失败"));
}

export async function listPlatformAdmins(platformId: number) {
  const response = await apiFetch(`/platforms/${platformId}/admins`);
  if (!response.ok) {
    throw new Error(`获取平台负责人失败: ${response.status}`);
  }
  return response.json();
}

export async function assignPlatformAdmin(platformId: number, userId: number) {
  const response = await apiFetch(`/platforms/${platformId}/admins`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId }),
  });
  if (!response.ok) {
    throw new Error(`更新平台负责人失败: ${response.status}`);
  }
  return response.json();
}

export async function removePlatformAdmin(platformId: number, userId: number) {
  const response = await apiFetch(`/platforms/${platformId}/admins/${userId}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(`移除平台负责人失败: ${response.status}`);
  }
  return response.json();
}

export async function updatePlatformOwner(platformId: number, userId: number) {
  const response = await apiFetch(`/platforms/${platformId}/owner`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId }),
  });
  if (!response.ok) {
    throw new Error(`更新平台主负责人失败: ${response.status}`);
  }
  return response.json();
}

export async function createPlatformRegistrationRequest(payload: PlatformRegistrationRequestPayload) {
  const response = await apiFetch("/platforms/registration-requests", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `提交平台注册申请失败: ${response.status}`));
  }
  return response.json();
}

export async function listMyPlatformRegistrationRequests() {
  const response = await apiFetch("/platforms/registration-requests/mine");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取我的平台注册申请失败: ${response.status}`));
  }
  return response.json();
}

export async function listPlatformRegistrationRequests() {
  const response = await apiFetch("/platforms/registration-requests");
  if (!response.ok) {
    throw new Error(`获取平台注册申请列表失败: ${response.status}`);
  }
  return response.json();
}

export async function approvePlatformRegistrationRequest(
  requestId: number,
  payload: PlatformRegistrationReviewPayload,
) {
  const response = await apiFetch(`/platforms/registration-requests/${requestId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`审批平台注册申请失败: ${response.status}`);
  }
  return response.json();
}

export async function rejectPlatformRegistrationRequest(
  requestId: number,
  payload: PlatformRegistrationReviewPayload,
) {
  const response = await apiFetch(`/platforms/registration-requests/${requestId}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`驳回平台注册申请失败: ${response.status}`);
  }
  return response.json();
}

export async function listUsers() {
  const response = await apiFetch("/auth/users");
  if (!response.ok) {
    throw new Error(`获取用户列表失败: ${response.status}`);
  }
  return response.json();
}

export async function updateUserRole(userId: number, payload: UserRoleUpdatePayload) {
  const response = await apiFetch(`/auth/users/${userId}/role`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新用户角色失败: ${response.status}`);
  }
  return response.json();
}

export async function listAdminRuntimes() {
  const response = await apiFetch("/admin/runtimes");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取 runtime 列表失败: ${response.status}`));
  }
  return response.json();
}

export async function listAdminRuntimesHistory() {
  const response = await apiFetch("/admin/runtimes?include_inactive=true");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取 runtime 历史失败: ${response.status}`));
  }
  return response.json();
}

export async function collectAdminRuntime(workspaceId: string) {
  const response = await apiFetch(`/admin/runtimes/${encodeURIComponent(workspaceId)}/collect`, {
    method: "POST",
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `回收 runtime 失败: ${response.status}`));
  }
  return response.json();
}

export async function getSystemNetworkSnapshot() {
  const response = await apiFetch("/admin/ips");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取服务器 IP 信息失败: ${response.status}`));
  }
  return response.json();
}

export async function addRouteFor80Network() {
  const response = await apiFetch(`/admin/ips/routes/80`, {
    method: "POST",
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `执行 80 网段路由失败: ${response.status}`));
  }
  return response.json();
}

export type AuditConversationQuery = {
  limit: number;
  offset: number;
  q?: string;
  sort_by?: "last_message_at" | "created_at" | "updated_at" | "message_count";
  sort_order?: "asc" | "desc";
  time_field?: "last_message_at" | "created_at" | "updated_at";
  time_from?: string;
  time_to?: string;
};

export type AuditConversationPage = { items: AuditConversationSummary[]; total: number; limit: number; offset: number };

export async function listAdminConversations(platformId?: number, options?: AuditConversationQuery, signal?: AbortSignal) {
  const query = new URLSearchParams();
  if (platformId) query.set("platform_id", String(platformId));
  Object.entries(options ?? {}).forEach(([key, value]) => {
    if (value !== undefined && value !== "") query.set(key, String(value));
  });
  const response = await apiFetch(`/admin/conversations?${query}`, { signal });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取审计会话失败: ${response.status}`));
  }
  return response.json();
}

export async function getAdminConversationDetail(sessionId: string, options?: { limit: number; before?: number }, signal?: AbortSignal) {
  const query = new URLSearchParams();
  Object.entries(options ?? {}).forEach(([key, value]) => {
    if (value !== undefined) query.set(key, String(value));
  });
  const response = await apiFetch(`/admin/conversations/${encodeURIComponent(sessionId)}?${query}`, { signal });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取审计会话详情失败: ${response.status}`));
  }
  return response.json();
}

export async function getSystemAuditOverview() {
  const response = await apiFetch("/admin/audit/overview");
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取系统审计概览失败: ${response.status}`));
  }
  return response.json();
}

export async function getAuditTrends(days: number, platformId?: number | null, breakdown?: boolean) {
  const params = new URLSearchParams({ days: String(days) });
  if (platformId != null) {
    params.set("platform_id", String(platformId));
  }
  if (breakdown) {
    params.set("breakdown", "true");
  }
  const response = await apiFetch(`/admin/audit/trends?${params.toString()}`);
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `获取审计趋势失败: ${response.status}`));
  }
  return response.json();
}

export async function getSessionWorkboard(sessionId: string) {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}/workboard`);
  if (!response.ok) {
    throw new Error(`获取任务清单失败: ${response.status}`);
  }
  return response.json();
}

export async function updateSessionWorkboard(sessionId: string, payload: WorkboardUpdatePayload) {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}/workboard`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`更新任务清单失败: ${response.status}`);
  }
  return response.json();
}

export async function deleteSession(sessionId: string) {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(`删除会话失败: ${response.status}`);
  }
  return response.json();
}

export async function renameSession(sessionId: string, title: string) {
  const response = await apiFetch(
    `/agent/sessions/${encodeURIComponent(sessionId)}/title?title=${encodeURIComponent(title)}`,
    { method: "PATCH" },
  );
  if (!response.ok) {
    throw new Error(`重命名会话失败: ${response.status}`);
  }
  return response.json();
}

export async function listSkills(sessionId: string) {
  const response = await apiFetch(`/agent/skills?session_id=${encodeURIComponent(sessionId)}`);
  if (!response.ok) {
    throw new Error(`获取技能列表失败: ${response.status}`);
  }
  return response.json();
}

export async function uploadSkill(sessionId: string, skillFile: File) {
  const formData = new FormData();
  formData.append("skill_file", skillFile);

  const response = await apiFetch(`/agent/skills/upload?session_id=${encodeURIComponent(sessionId)}`, {
    method: "POST",
    body: formData,
  });

  if (!response.ok) {
    throw new Error(`上传技能失败: ${response.status}`);
  }

  return response.json();
}

export async function listFiles(sessionId: string) {
  const response = await apiFetch(`/agent/files?session_id=${encodeURIComponent(sessionId)}`);
  if (!response.ok) {
    throw new Error(`获取文件列表失败: ${response.status}`);
  }
  return response.json();
}

export async function readFileContent(sessionId: string, fileId: string) {
  const response = await apiFetch(`/agent/files/${fileId}/content?session_id=${encodeURIComponent(sessionId)}`);
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `读取文件失败: ${response.status}`));
  }
  return response.json();
}

export async function updateFileContent(sessionId: string, fileId: string, content: string) {
  const response = await apiFetch(`/agent/files/${fileId}/content?session_id=${encodeURIComponent(sessionId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `保存文件失败: ${response.status}`));
  }
  return response.json();
}

export async function uploadFile(sessionId: string, file: File) {
  const formData = new FormData();
  formData.append("upload_file", file);

  const response = await apiFetch(`/agent/files/upload?session_id=${encodeURIComponent(sessionId)}`, {
    method: "POST",
    body: formData,
  });

  if (!response.ok) {
    throw new Error(`上传文件失败: ${response.status}`);
  }

  return response.json();
}

export async function getFileLink(sessionId: string, fileId: string, signal: AbortSignal) {
  const path = `/agent/files/${encodeURIComponent(fileId)}`;
  const query = `session_id=${encodeURIComponent(sessionId)}`;
  const response = await apiFetch(`${path}/link?${query}`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "文件不可用"));
  const { data } = await response.json();
  return {
    url: `${API_BASE}${path}/download?${query}&ticket=${encodeURIComponent(data.ticket)}`,
    expires: data.expires_in as number,
  };
}

export function getDownloadUrl(sessionId: string, fileId: string) {
  const token = encodeURIComponent(getAccessToken());
  return `${API_BASE}/agent/files/${fileId}/download?session_id=${encodeURIComponent(sessionId)}&access_token=${token}`;
}

export async function abortSession(sessionId: string) {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/abort`, {
    method: "POST",
  });
  if (!response.ok) {
    throw new Error(`中断会话失败: ${response.status}`);
  }
  return response.json();
}

export async function listSubagents(sessionId: string) {
  const response = await apiFetch(`/agent/sessions/${encodeURIComponent(sessionId)}/subagents`);
  if (!response.ok) {
    throw new Error(`获取子代理列表失败: ${response.status}`);
  }
  return response.json();
}

export async function cancelSubagent(sessionId: string, subagentId: string) {
  const response = await apiFetch(
    `/agent/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentId)}/cancel`,
    { method: "POST" },
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `停止子代理失败: ${response.status}`));
  }
  return response.json();
}

export async function destroySubagent(sessionId: string, subagentId: string) {
  const response = await apiFetch(
    `/agent/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentId)}/destroy`,
    { method: "POST" },
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `销毁子代理失败: ${response.status}`));
  }
  return response.json();
}

export type ScheduleSpec =
  | { type: "interval"; every_seconds: number; anchor_at?: string | null }
  | { type: "daily"; time: string }
  | { type: "workday"; time: string }
  | { type: "weekly"; weekdays: number[]; time: string }
  | { type: "cron"; expression: string };

export type ScheduleTask = {
  task_id: string;
  title: string;
  prompt: string;
  status: "pending_approval" | "active" | "paused" | "completed" | "expired" | "archived";
  target_mode: "existing_session" | "new_session_per_run";
  target_session_id?: string | null;
  target_conversation_id?: string | null;
  new_session_title_prefix?: string | null;
  schedule: ScheduleSpec;
  timezone: string;
  starts_at?: string | null;
  ends_at?: string | null;
  next_run_at?: string | null;
  execution: {
    timeout_seconds: number;
    concurrency_policy: "skip" | "queue";
    missed_run_policy: "skip" | "run_once" | "catch_up";
    max_runs?: number | null;
  };
  run_count: number;
  max_runs?: number | null;
  last_run_at?: string | null;
  last_successful_run_at?: string | null;
  last_failure_reason?: string | null;
  consecutive_failure_count: number;
  created_via: "ui" | "api" | "agent";
  created_session_id?: string | null;
  revision: number;
  created_at: string;
  updated_at: string;
  next_runs: string[];
};

export type ScheduleRun = {
  run_id: string;
  task_id: string;
  trigger_at: string;
  scheduled_for: string;
  status: "queued" | "running" | "succeeded" | "failed" | "skipped" | "timed_out" | "cancelled";
  session_id?: string | null;
  conversation_id?: string | null;
  agent_run_id?: string | null;
  attempt: number;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  error?: string | null;
  result_summary?: string | null;
  created_at: string;
  updated_at: string;
};

export type ScheduleListResult = {
  items: ScheduleTask[];
  total: number;
};

export type ScheduleCreatePayload = {
  title: string;
  prompt: string;
  target: {
    mode: "existing_session" | "new_session_per_run";
    session_id?: string | null;
    new_session_title_prefix?: string | null;
  };
  schedule: ScheduleSpec;
  timezone: string;
  starts_at?: string | null;
  ends_at?: string | null;
  execution: ScheduleTask["execution"];
};

async function readScheduleError(response: Response, fallback: string) {
  return readErrorMessage(response, fallback);
}

export async function listSchedules(status?: string, search?: string) {
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (search) params.set("search", search);
  const query = params.size ? `?${params.toString()}` : "";
  const response = await apiFetch(`/agent/schedules${query}`);
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "获取定时任务失败"));
  }
  return response.json() as Promise<ScheduleListResult>;
}

export async function createSchedule(payload: ScheduleCreatePayload) {
  const response = await apiFetch("/agent/schedules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "创建定时任务失败"));
  }
  const result = await response.json();
  return result.data as ScheduleTask;
}

export async function updateSchedule(taskId: string, payload: Record<string, unknown>) {
  const response = await apiFetch(`/agent/schedules/${encodeURIComponent(taskId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "更新定时任务失败"));
  }
  return response.json() as Promise<ScheduleTask>;
}

export async function scheduleAction(
  taskId: string,
  action: "pause" | "resume" | "approve" | "reject" | "run" | "restore",
) {
  const response = await apiFetch(
    `/agent/schedules/${encodeURIComponent(taskId)}/${action}`,
    { method: "POST" },
  );
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "操作定时任务失败"));
  }
  return response.json();
}

export async function deleteSchedule(taskId: string) {
  const response = await apiFetch(`/agent/schedules/${encodeURIComponent(taskId)}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "归档定时任务失败"));
  }
  return response.json() as Promise<ScheduleTask>;
}

export async function listScheduleRuns(taskId: string) {
  const response = await apiFetch(`/agent/schedules/${encodeURIComponent(taskId)}/runs`);
  if (!response.ok) {
    throw new Error(await readScheduleError(response, "获取执行历史失败"));
  }
  const result = await response.json();
  return (result.data ?? []) as ScheduleRun[];
}

export async function forkSessionTimeline(sessionId: string, messageId: string) {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/timeline/fork`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message_id: messageId }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `分叉会话失败: ${response.status}`));
  }
  return (await response.json()) as TimelineForkResponse;
}

export async function rerunSessionTimeline(sessionId: string, messageId: string) {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/timeline/rerun`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message_id: messageId }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `重新生成失败: ${response.status}`));
  }
  return (await response.json()) as TimelineRerunResponse;
}

export async function editSessionTimeline(sessionId: string, messageId: string, content: string, before: string | null) {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/timeline/edit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message_id: messageId, content, before }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `编辑失败: ${response.status}`));
  }
  return (await response.json()) as { success: boolean; message_id: string; transcript_page: WorkbenchTranscriptPage["transcript_page"] };
}

export async function streamChat(
  sessionId: string,
  message: string,
  allowNetwork: boolean,
  onEvent: (event: Record<string, unknown>) => void,
  abortSignal?: AbortSignal,
  options?: { fileIds?: string[]; replaceLastUserMessage?: boolean; clientMessageId?: string; reasoningEffort?: string | null; disabledCapabilityIds?: string[] },
) {
  return streamSse(
    "/agent/chat",
    {
      session_id: sessionId,
      message,
      allow_network: allowNetwork,
      replace_last_user_message: Boolean(options?.replaceLastUserMessage),
      file_ids: options?.fileIds ?? [],
      client_message_id: options?.clientMessageId ?? null,
      reasoning_effort: options?.reasoningEffort ?? null,
      disabled_capability_ids: options?.disabledCapabilityIds ?? [],
    },
    onEvent,
    abortSignal,
  );
}

export async function getSessionElicitation(sessionId: string, signal?: AbortSignal): Promise<ElicitationState> {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/elicitation`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取提问状态失败"));
  return (await response.json()).data;
}

export async function getCrossChatInbox(sessionId: string, signal: AbortSignal): Promise<string | null> {
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/cross-chat/inbox`, { signal, cache: "no-store" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取跨会话收件状态失败"));
  return (await response.json()).data.cursor;
}

export type CrossChatReceipt = {
  delivery_id: string;
  status: string;
  mode: "queue" | "start" | "steer";
  direction: "sent" | "received";
  peer_title: string | null;
  peer_session_id: string | null;
  run_status: string | null;
  detail: string | null;
  message: string;
  created_at: string;
  expires_at: string;
};

export async function listCrossChatDeliveries(sessionId: string, before: string | null, signal: AbortSignal) {
  const query = before ? `?before=${encodeURIComponent(before)}` : "";
  const response = await apiFetch(`/agent/${encodeURIComponent(sessionId)}/cross-chat/deliveries${query}`, { signal, cache: "no-store" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "读取跨会话投递失败"));
  return (await response.json()).data as { items: CrossChatReceipt[]; next_cursor: string | null };
}

export async function cancelCrossChatDelivery(sessionId: string, deliveryId: string) {
  const response = await apiFetch(
    `/agent/${encodeURIComponent(sessionId)}/cross-chat/deliveries/${encodeURIComponent(deliveryId)}/cancel`, { method: "POST" },
  );
  if (!response.ok) throw new Error(await readErrorMessage(response, "撤销投递失败"));
}

export async function streamElicitationResponse(
  sessionId: string,
  requestId: string,
  responses: ElicitationResponseItem[],
  onEvent: (event: Record<string, unknown>) => void,
  abortSignal?: AbortSignal,
  options?: { clientMessageId?: string },
) {
  return streamSse(
    `/agent/${encodeURIComponent(sessionId)}/elicitation/${encodeURIComponent(requestId)}/respond`,
    { responses, client_message_id: options?.clientMessageId ?? null },
    onEvent,
    abortSignal,
    { sessionId, allowInitialSequenceOffset: true },
  );
}

async function streamSse(
  path: string,
  payload: Record<string, unknown>,
  onEvent: (event: Record<string, unknown>) => void,
  abortSignal?: AbortSignal,
  options?: { sessionId: string; allowInitialSequenceOffset?: boolean },
) {
  const headers = new Headers({ "Content-Type": "application/json" });
  const token = getAccessToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  let streamOpened = false;

  try {
    const response = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: abortSignal,
    });

    await checkServiceAvailability(response);
    if (!response.ok || !response.body) {
      const detail = await readErrorMessage(response, `对话请求失败: ${response.status}`);
      if (path === "/agent/chat" && response.status === 409) throw new SessionRunConflictError(detail);
      throw new Error(detail);
    }

    streamOpened = true;
    const sessionId = options?.sessionId ?? (typeof payload.session_id === "string" ? payload.session_id : undefined);
    await consumeResumableRun(response.body, (id, cursor, signal) => resumeRunBody(sessionId!, id, cursor, signal), onEvent,
      { sessionId, signal: abortSignal, allowInitialSequenceOffset: options?.allowInitialSequenceOffset,
        onTransportStatus: (state) => onEvent({ type: "transport_status", payload: { state } }) });
  } catch (error) {
    if (error instanceof ServiceRestartingError || error instanceof SessionRunConflictError
        || error instanceof RunStreamInterruptedError || error instanceof RunReplayExpiredError) throw error;
    if (error instanceof Error && error.name === "AbortError") {
      throw error;
    }

    const detail = error instanceof Error && error.message ? error.message : "unknown error";
    if (streamOpened) {
      throw new Error(`对话流已中断，通常是代理超时、连接被重置，或长时间没有新事件: ${detail}`);
    }
    throw new Error(`对话请求失败: ${detail}`);
  }
}

export type MemorySettings = { use_memory: boolean; auto_learn: boolean; search_history: boolean; temporary: boolean };
export type PersonalMemory = {
  id: string; content: string; state: "active" | "paused";
};
export type MemoryData = { instructions: string; settings: MemorySettings; total: number; matched: number; page: number; page_size: number; entries: PersonalMemory[] };

export async function requestMemory(sessionId?: string, path = "", method = "GET", body?: object, page = 1, q = ""): Promise<MemoryData> {
  const query = new URLSearchParams({ page: String(page) });
  if (sessionId) query.set("session_id", sessionId);
  const response = await apiFetch("/me/memory" + path + "?" + query, {
    method, headers: { "Content-Type": "application/json", "X-Memory-Filter": encodeURIComponent(q) }, body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "无法加载个人记忆，请稍后重试"));
  return response.json();
}
