import { useCallback, useEffect, useState } from "react";
import {
  getExtensionPreview, getPlatformPresetSkills, installExtension, listExtensions,
  removePlatformPresetSkill, setExtensionStatus, type ExtensionEntry, type PresetSkill,
} from "../../api/client";

export function PlatformPresetSkills({ platformId, onSize }: { platformId: number; onSize: (bytes: number) => void }) {
  const [presets, setPresets] = useState<PresetSkill[]>([]);
  const [market, setMarket] = useState<ExtensionEntry[]>([]);
  const [selected, setSelected] = useState<ExtensionEntry>();
  const [versions, setVersions] = useState<string[]>([]);
  const [version, setVersion] = useState("");
  const [manage, setManage] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    const [installed, entries] = await Promise.all([
      getPlatformPresetSkills(platformId), listExtensions({ platformId, managed: true }),
    ]);
    setPresets(installed.data.entries);
    setMarket(entries.data.filter((entry) => entry.kind === "skill"));
    onSize(installed.data.total_size);
  }, [onSize, platformId]);

  useEffect(() => {
    setSelected(undefined);
    setVersion("");
    void refresh().catch((reason: Error) => setError(reason.message));
  }, [refresh]);

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  async function select(entryId: string) {
    const entry = market.find((item) => item.entry_id === entryId);
    setSelected(entry);
    setVersions([]);
    setVersion("");
    if (!entry) return;
    await act(async () => {
      const { data } = await getExtensionPreview(entry.entry_id, { platformId, version: entry.current_version });
      setVersions(data.versions?.map((item) => item.version) ?? [entry.current_version]);
      setVersion(entry.current_version);
    });
  }

  return <section className="resource-card">
    <div className="flex-row">
      <strong>预置技能</strong>
      <button className="action-button small" onClick={() => setManage(!manage)}>{manage ? "收起市场管理" : "市场管理"}</button>
    </div>
    {error && <p role="alert">{error}</p>}
    <div className="flex-row">
      <select aria-label="选择市场技能" value={selected?.entry_id ?? ""} disabled={busy} onChange={(event) => void select(event.target.value)}>
        <option value="">选择市场技能</option>
        {market.filter((entry) => entry.status === "active").map((entry) => <option value={entry.entry_id} key={entry.entry_id}>{entry.name}</option>)}
      </select>
      <select aria-label="技能版本" disabled={busy || !versions.length} value={version} onChange={(event) => setVersion(event.target.value)}>
        {versions.map((item) => <option key={item} value={item}>v{item}</option>)}
      </select>
      <button className="action-button small" disabled={busy || !selected || !version}
        onClick={() => selected && void act(() => installExtension(selected.entry_id, "platform", { platformId, version }))}>设为预置</button>
    </div>
    {presets.map((item) => <div className="flex-row" key={item.entry_id}>
      <span>{item.name} · v{item.version} · {(item.size / (1024 * 1024)).toFixed(1)} MB{item.paused ? " · 已暂停" : ""}{item.version !== item.current_version ? ` · 可选 v${item.current_version}` : ""}</span>
      <button className="action-button small" disabled={busy} onClick={() => void act(() => removePlatformPresetSkill(platformId, item.entry_id))}>移除预置</button>
    </div>)}
    {manage && market.map((item) => <div className="flex-row" key={item.entry_id}>
      <span>{item.name} · {item.submitter_name} · {item.status === "unlisted" ? "已下架" : "已上架"}</span>
      <button className="action-button small" disabled={busy} onClick={() => void act(() => setExtensionStatus(item, { platformId }))}>{item.status === "unlisted" ? "重新上架" : "下架"}</button>
    </div>)}
  </section>;
}
