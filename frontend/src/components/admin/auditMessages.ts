import type { AuditConversationDetail } from "../../api/client";
import { fromTranscriptMessages } from "../../pages/workbench/transcript";

export function isRuntimeActive(status: string) {
  return ["provisioning", "running", "executing"].includes(status);
}

export function getRuntimeStatusLabel(status: string) {
  if (status === "running") return "运行中";
  if (status === "executing") return "执行中";
  if (status === "provisioning") return "创建中";
  if (status === "expired") return "已过期";
  if (status === "collected") return "已回收";
  if (status === "failed") return "已失效";
  if (status === "missing") return "容器丢失";
  return status;
}

export function getRuntimeStatusClass(status: string) {
  if (status === "running" || status === "executing" || status === "provisioning") return "approved";
  if (status === "expired" || status === "failed" || status === "missing") return "rejected";
  return "returned";
}

export function convertAuditDetailToChatMessages(detail: AuditConversationDetail | null) {
  return fromTranscriptMessages(detail?.transcript ?? []);
}
