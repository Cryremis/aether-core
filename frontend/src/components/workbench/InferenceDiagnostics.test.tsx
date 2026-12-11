import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, expect, it } from "vitest";

import type { InferenceAttempt } from "../../api/client";
import { AppPreferencesProvider } from "../../i18n";
import { InferenceMessageMetrics } from "./InferenceDiagnostics";

const languageKey = "aethercore_language";
let previousLanguage: string | null;

beforeEach(() => {
  previousLanguage = localStorage.getItem(languageKey);
  localStorage.setItem(languageKey, "zh-CN");
});

afterEach(() => {
  if (previousLanguage === null) localStorage.removeItem(languageKey);
  else localStorage.setItem(languageKey, previousLanguage);
});

function renderReasonText(reasons: InferenceAttempt["telemetry"]["divergence_reason"][]) {
  const attempts = reasons.map((reason, index): InferenceAttempt => ({
    cursor: index + 1,
    attempt_id: `attempt-${index}`,
    run_id: "run-1",
    turn_index: 1,
    model: "test-model",
    status: "completed",
    telemetry: { cache_friendly_prompt_mode: true, divergence_reason: reason, prefix_diverged_at_index: 0 },
  }));

  const container = document.createElement("div");
  container.innerHTML = renderToStaticMarkup(
    <AppPreferencesProvider>
      <InferenceMessageMetrics attempts={attempts} onOpen={() => {}} />
    </AppPreferencesProvider>,
  );
  return container.querySelector(".inference-metrics > :last-child")?.textContent;
}

it.each([
  ["first_attempt", "首次请求"],
  ["unchanged", "无变化"],
  ["clean_append", "仅追加消息"],
  ["runtime_snapshot_changed", "运行状态快照变更"],
  ["system_prompt_changed", "系统提示词变更"],
  ["tools_changed", "工具定义变更"],
  ["history_compacted_or_edited", "历史消息被压缩或编辑"],
  ["deployment_changed", "模型部署变更"],
  ["new_backend_reason", "new_backend_reason"],
  [undefined, "—"],
])("renders only the reason for %s", (reason, expected) => {
  expect(renderReasonText([reason])).toBe(expected);
});

it("keeps distinct reasons from the same turn in request order", () => {
  expect(renderReasonText(["runtime_snapshot_changed", "system_prompt_changed", "clean_append", "system_prompt_changed"]))
    .toBe("运行状态快照变更 · 系统提示词变更 · 仅追加消息");
});
