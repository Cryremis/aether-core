import { useEffect, useMemo, useRef } from "react";

import type { InferenceAttempt, InferenceDiagnostics } from "../../api/client";
import { useAppPreferences } from "../../i18n";
import { WorkbenchIcons as Icons } from "./WorkbenchIcons";

const EMPTY: InferenceAttempt[] = [];

export function summarizeInference(attempts: InferenceAttempt[]) {
  const metrics = attempts.map(({ telemetry }) => telemetry);
  const firstTokens = metrics.flatMap(({ ttft_ms }) => ttft_ms == null ? [] : [ttft_ms]);
  const tokenIntervals = metrics.flatMap(({ tpot_ms }) => tpot_ms == null ? [] : [tpot_ms]);
  const sum = (values: number[]) => values.reduce((total, value) => total + value, 0);
  const prompt = sum(metrics.map(({ prompt_tokens }) => prompt_tokens ?? 0));
  const cached = sum(metrics.map(({ cached_tokens }) => cached_tokens ?? 0));
  return {
    prompt, cached,
    completion: sum(metrics.map(({ completion_tokens }) => completion_tokens ?? 0)),
    reasoning: sum(metrics.map(({ reasoning_tokens }) => reasoning_tokens ?? 0)),
    reported: metrics.some(({ usage_reported }) => usage_reported),
    hitRate: prompt ? cached / prompt : null,
    ttft: firstTokens[0],
    avgTtft: firstTokens.length ? sum(firstTokens) / firstTokens.length : undefined,
    tpot: tokenIntervals.length ? sum(tokenIntervals) / tokenIntervals.length : undefined,
    model: sum(metrics.map(({ llm_e2e_ms }) => llm_e2e_ms ?? 0)),
    tools: sum(metrics.map(({ tool_exec_ms }) => tool_exec_ms ?? 0)),
    overhead: sum(metrics.map(({ queue_db_overhead_ms }) => queue_db_overhead_ms ?? 0)),
  };
}

function formatDuration(ms?: number | null) {
  if (ms == null) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`;
}

function formatRate(rate?: number | null) {
  return rate == null ? "—" : `${(rate * 100).toFixed(1)}%`;
}

function useNumber() {
  const { language } = useAppPreferences();
  return useMemo(() => new Intl.NumberFormat(language), [language]);
}

const prefixReasons = new Map<string, [string, string]>([
  ["first_attempt", ["首次请求", "First request"]],
  ["unchanged", ["无变化", "Unchanged"]],
  ["clean_append", ["仅追加消息", "Only messages appended"]],
  ["runtime_snapshot_changed", ["运行状态快照变更", "Runtime state snapshot changed"]],
  ["system_prompt_changed", ["系统提示词变更", "System prompt changed"]],
  ["tools_changed", ["工具定义变更", "Tool definitions changed"]],
  ["history_compacted_or_edited", ["历史消息被压缩或编辑", "History compacted or edited"]],
  ["deployment_changed", ["模型部署变更", "Model deployment changed"]],
]);

export function InferenceMessageMetrics({ attempts, onOpen }: { attempts: InferenceAttempt[]; onOpen: () => void }) {
  const { language } = useAppPreferences();
  const en = language === "en-US";
  const numbers = useNumber();
  const summary = summarizeInference(attempts);
  const reasons = new Set(attempts.flatMap(({ telemetry }) => telemetry.divergence_reason ? [telemetry.divergence_reason] : []));
  const reasonText = Array.from(reasons, (reason) => prefixReasons.get(reason)?.[en ? 1 : 0] ?? reason).join(" · ");
  return (
    <button type="button" className="elapsed-badge inference-metrics" onClick={onOpen} title={en ? "Open inference diagnostics" : "打开推理诊断"}>
      <span>TTFT {formatDuration(summary.ttft)}</span>
      <span>TPOT {formatDuration(summary.tpot)}</span>
      <span>{en ? "Total" : "总令牌"} {summary.reported ? numbers.format(summary.prompt + summary.completion) : "—"}</span>
      <span>{en ? "Cached" : "缓存"} {summary.reported ? `${numbers.format(summary.cached)} · ${formatRate(summary.hitRate)}` : "—"}</span>
      <span>{en ? "Reasoning" : "思考"} {summary.reported ? numbers.format(summary.reasoning) : "—"}</span>
      <span>{reasonText || "—"}</span>
    </button>
  );
}

type DrawerProps = {
  data: InferenceDiagnostics | null;
  pending: boolean;
  error: string;
  onClose: () => void;
  onRetry: () => void;
  onLoadOlder: () => void;
  onModeChange: (enabled: boolean) => void;
};

export function InferenceDrawer({ data, pending, error, onClose, onRetry, onLoadOlder, onModeChange }: DrawerProps) {
  const { language } = useAppPreferences();
  const en = language === "en-US";
  const numbers = useNumber();
  const dialog = useRef<HTMLDialogElement>(null);
  const attempts = data?.items ?? EMPTY;
  const sessionTotals = data?.cohorts?.reduce((total, row) => ({
    count: total.count + row.attempts, prompt: total.prompt + row.prompt, cached: total.cached + row.cached,
    samples: total.samples + row.ttft_samples, ttft: total.ttft + row.ttft_total, model: total.model + row.model,
    tools: total.tools + row.tools, overhead: total.overhead + row.overhead,
  }), { count: 0, prompt: 0, cached: 0, samples: 0, ttft: 0, model: 0, tools: 0, overhead: 0 });
  const summary = sessionTotals ? { ...sessionTotals,
    hitRate: sessionTotals.prompt ? sessionTotals.cached / sessionTotals.prompt : null,
    avgTtft: sessionTotals.samples ? sessionTotals.ttft / sessionTotals.samples : undefined,
  } : { ...summarizeInference(attempts), count: attempts.length };
  const chart = [
    { key: "model", label: en ? "Model" : "模型推理", value: summary.model },
    { key: "tools", label: en ? "Tools" : "工具与网页", value: summary.tools },
    { key: "overhead", label: en ? "Queue & DB" : "排队与落盘", value: summary.overhead },
  ];
  const total = chart.reduce((value, part) => value + part.value, 0);
  const turns = useMemo(() => {
    const grouped = new Map<number, InferenceAttempt[]>();
    for (const attempt of [...attempts].reverse()) {
      if (attempt.turn_index == null) continue;
      const turn = grouped.get(attempt.turn_index) ?? [];
      turn.push(attempt);
      grouped.set(attempt.turn_index, turn);
    }
    return Array.from(grouped, ([turn, items]) => ({ turn, items, ...summarizeInference(items) }));
  }, [attempts]);
  const maxPrompt = turns.reduce((maximum, turn) => Math.max(maximum, turn.prompt), 1);
  const cohort = [false, true].map((friendly) => {
    const full = data?.cohorts?.find((item) => item.mode === Number(friendly));
    if (full) return { friendly, count: full.attempts, hitRate: full.prompt ? full.cached / full.prompt : null,
      avgTtft: full.ttft_samples ? full.ttft_total / full.ttft_samples : undefined };
    const items = attempts.filter(({ telemetry }) => telemetry.cache_friendly_prompt_mode === friendly);
    return { friendly, count: items.length, ...summarizeInference(items) };
  });

  useEffect(() => {
    const current = dialog.current;
    current?.showModal();
    return () => current?.close();
  }, []);

  return (
    <dialog ref={dialog} className="inference-drawer" aria-labelledby="inference-drawer-title"
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="inference-drawer__inner">
        <header className="inference-drawer__header">
          <div>
            <h2 id="inference-drawer-title">{en ? "Inference diagnostics" : "推理诊断"}</h2>
            <p>{en ? "Model latency, token usage and prefix stability" : "模型延迟、令牌用量与前缀稳定性"}</p>
          </div>
          <button type="button" className="icon-button subtle" onClick={onClose} aria-label={en ? "Close" : "关闭"}><Icons.Close /></button>
        </header>
        <div className="inference-mode">
          <div>
            <strong>{en ? "Prefix cache experiment" : "前缀缓存实验"}</strong>
            <p>{en ? "Mode applies to the next run in this conversation." : "切换后对本会话的下一次运行生效。"}</p>
          </div>
          <div className="inference-mode__choices" role="group" aria-label={en ? "Prompt variant" : "提示词模式"}>
            {[false, true].map((friendly) => <button key={String(friendly)} type="button" disabled={!data || pending}
              aria-pressed={data?.cache_friendly_prompt_mode === friendly} onClick={() => onModeChange(friendly)}>
              {friendly ? (en ? "B · Cache-friendly" : "B · 缓存友好") : (en ? "A · Baseline" : "A · 基准")}
            </button>)}
          </div>
        </div>
        {error && <p className="inference-drawer__error" role="alert">{error} <button type="button" onClick={onRetry}>{en ? "Retry" : "重试"}</button></p>}
        {!data && !error && <p className="inference-drawer__empty" role="status">{en ? "Loading diagnostics…" : "正在读取推理指标…"}</p>}
        {data && !attempts.length && <p className="inference-drawer__empty">{en ? "Metrics will appear after the first model request." : "完成一次模型请求后，这里会显示推理指标。"}</p>}
        {attempts.length > 0 && <>
          <section className="inference-kpis" aria-label={en ? "Session totals" : "会话汇总"}>
            <div><span>{en ? "Cache hit rate" : "缓存命中率"}</span><strong>{formatRate(summary.hitRate)}</strong><small>{numbers.format(summary.cached)} / {numbers.format(summary.prompt)} tokens</small></div>
            <div><span>{en ? "Average TTFT" : "平均 TTFT"}</span><strong>{formatDuration(summary.avgTtft)}</strong><small>{en ? `${summary.count} attempts` : `${summary.count} 次模型请求`}</small></div>
            <div><span>{en ? "Measured time" : "累计观测耗时"}</span><strong>{formatDuration(total)}</strong><small>{en ? "Model, tools, queue & DB" : "推理、工具、排队与落盘"}</small></div>
          </section>
          <section className="inference-card">
            <h3>{en ? "Latency breakdown" : "耗时拆分"}</h3>
            <div className="inference-waterfall" aria-hidden="true">{chart.map((part) => <span key={part.key} data-series={part.key} style={{ flexGrow: total ? part.value / total : 0 }} />)}</div>
            <div className="inference-legend">{chart.map((part) => <div key={part.key}><i data-series={part.key} /><span>{part.label}</span><b>{formatDuration(part.value)}</b></div>)}</div>
          </section>
          <section className="inference-card">
            <h3>{en ? "A/B comparison" : "A/B 对照"}</h3>
            <div className="inference-cohorts">{cohort.map((mode) => <div key={String(mode.friendly)}>
              <span>{mode.friendly ? (en ? "B · Cache-friendly" : "B · 缓存友好") : (en ? "A · Baseline" : "A · 基准")}</span>
              <strong>{formatRate(mode.hitRate)}</strong>
              <small>{mode.count ? `${formatDuration(mode.avgTtft)} TTFT · ${en ? `${mode.count} attempts` : `${mode.count} 次请求`}` : (en ? "No attempts" : "暂无样本")}</small>
            </div>)}</div>
          </section>
          <section className="inference-card">
            <h3>{en ? "Turn history" : "逐轮趋势"}</h3>
            <div className="inference-table-wrap"><table className="inference-table">
              <thead><tr><th>{en ? "Turn" : "轮次"}</th><th>{en ? "Prompt / cached" : "输入 / 缓存"}</th><th>TTFT</th><th>{en ? "Mode" : "模式"}</th></tr></thead>
              <tbody>{turns.map((item) => <tr key={item.turn}>
                <th scope="row">{en ? "Turn" : "第"} {item.turn}{en ? "" : " 轮"}</th>
                <td><span>{item.reported ? `${numbers.format(item.prompt)} / ${numbers.format(item.cached)}` : "—"}</span>
                  <div className="inference-token-bar" aria-hidden="true" style={{ width: `${100 * item.prompt / maxPrompt}%` }}>
                    <span style={{ width: `${Math.min(1, item.hitRate ?? 0) * 100}%` }} />
                  </div>
                </td>
                <td>{formatDuration(item.ttft)}</td>
                <td>{Array.from(new Set(item.items.map(({ telemetry }) => telemetry.cache_friendly_prompt_mode ? "B" : "A"))).join(" / ")}{item.items.some(({ telemetry }) => telemetry.compaction_triggered) && <span className="inference-compact-mark">{en ? "Compacted" : "已压缩"}</span>}</td>
              </tr>)}</tbody>
            </table></div>
            {data?.next_before && <button type="button" disabled={pending} className="inference-older" onClick={onLoadOlder}>{en ? "Load older attempts" : "加载更早的请求"}</button>}
          </section>
        </>}
      </div>
    </dialog>
  );
}
