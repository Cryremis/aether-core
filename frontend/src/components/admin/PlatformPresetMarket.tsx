import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { listExtensions, setExtensionStatus, type ExtensionEntry } from "../../api/client";
import { CapabilityPreviewDialog } from "../workbench/CapabilityPreviewDialog";
import { WorkbenchIcons as Icons } from "../workbench/WorkbenchIcons";
import { PresetKindFilter, type PresetKind } from "./PresetKindFilter";

export function PlatformPresetMarket({ platformId, installedVersions, onClose, onInstalled }: {
  platformId: number;
  installedVersions: ReadonlyMap<string, string>;
  onClose: () => void;
  onInstalled: () => Promise<void>;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [entries, setEntries] = useState<ExtensionEntry[]>([]);
  const [preview, setPreview] = useState<ExtensionEntry>();
  const [filter, setFilter] = useState<PresetKind>("all");
  const [query, setQuery] = useState("");
  const [manage, setManage] = useState(false);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [statusBusy, setStatusBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const dialog = dialogRef.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);

  useEffect(() => {
    let current = true;
    setLoading(true);
    setError("");
    void listExtensions({ platformId, ...(manage ? { managed: true } : {}) })
      .then(({ data }) => { if (current) setEntries(data); })
      .catch((reason: Error) => { if (current) setError(reason.message); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [platformId, manage, revision]);

  async function changeStatus(item: ExtensionEntry) {
    setStatusBusy(true);
    setError("");
    try {
      await setExtensionStatus(item, { platformId });
      setRevision((value) => value + 1);
      await onInstalled();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "更新失败");
    } finally {
      setStatusBusy(false);
    }
  }

  const search = query.trim().toLowerCase();
  const visible = entries.filter((item) => (filter === "all" || item.kind === filter)
    && [item.name, item.description, item.submitter_name].some((value) => value?.toLowerCase().includes(search)));

  return createPortal(<>
    <dialog ref={dialogRef} className="market-dialog preset-market-dialog" aria-label="扩展市场"
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="preset-market-dialog__content">
        <header className="market-dialog__header">
          <div className="market-dialog__heading">
            <span className="market-dialog__icon"><Icons.Store /></span>
            <div><h4>{manage ? "管理本平台发布" : "扩展市场"}</h4>
              <p>{manage ? "上架或下架本平台发布的技能和 MCP。" : "选择技能或 MCP，安装为当前平台的预置。"}</p></div>
          </div>
          <button type="button" className="icon-button" aria-label="关闭扩展市场" onClick={onClose}><Icons.Close /></button>
        </header>
        <div className="preset-market-dialog__toolbar">
          <label className="market-search"><Icons.Search />
            <input type="search" aria-label="搜索扩展" placeholder="搜索名称、说明或发布者" value={query} onChange={(event) => setQuery(event.target.value)} />
          </label>
          <PresetKindFilter value={filter} onChange={setFilter} />
          <button type="button" className="text-button" disabled={statusBusy}
            onClick={() => { setManage(!manage); setFilter("all"); setQuery(""); setLoading(true); }}>
            {manage ? "返回扩展市场" : "管理本平台发布"}
          </button>
        </div>
        <div className="market-dialog__body">
          {error && <p className="market-dialog__error" role="alert">{error}</p>}
          {loading ? <p className="preset-empty" role="status">正在加载扩展…</p> :
            !visible.length ? <p className="preset-empty">{search || filter !== "all" ? "没有匹配的扩展" : "暂无扩展"}</p> :
              <ul className="preset-list">{visible.map((item) => {
                const installed = installedVersions.get(item.entry_id);
                return <li className="preset-row" key={item.entry_id}>
                  <span className={item.kind === "mcp" ? "preset-icon preset-icon--mcp" : "preset-icon"}>
                    {item.kind === "mcp" ? <Icons.Braces /> : <Icons.Sparkles />}
                  </span>
                  <div className="preset-row__body">
                    <strong>{item.name}</strong>
                    {item.description && <p>{item.description}</p>}
                    <div className="preset-row__meta">
                      <span>{item.kind === "skill" ? "技能" : "MCP"}</span>
                      <span>v{item.current_version}</span>
                      <span>{item.market_scope === "global" ? "跨平台" : "本平台"}</span>
                      {manage && <span>{item.status === "unlisted" ? "已下架" : "已上架"}</span>}
                      {!manage && installed && <span>已预置 v{installed}</span>}
                    </div>
                  </div>
                  {manage ? <button type="button" className="fm-btn outline" disabled={statusBusy}
                    onClick={() => void changeStatus(item)}>{item.status === "unlisted" ? "重新上架" : "下架"}</button>
                    : <button type="button" className="fm-btn outline" aria-label={item.name + "，查看与安装"}
                      onClick={() => setPreview(item)}>查看与安装</button>}
                </li>;
              })}</ul>}
        </div>
      </div>
    </dialog>
    {preview && <CapabilityPreviewDialog key={preview.entry_id} target={{ extension: preview }} platformId={platformId}
      onClose={() => setPreview(undefined)} onInstalled={onInstalled} />}
  </>, document.body);
}
