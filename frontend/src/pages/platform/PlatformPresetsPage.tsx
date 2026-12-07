import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { useParams } from "react-router-dom";
import JSZip from "jszip";
import {
  deleteMcp, deletePlatformBaselineSkill, getPlatformPresetSkills, listPlatformCapabilities,
  removePlatformPresetSkill, saveMcp, uploadPlatformBaselineSkill,
  type LocalPlatformSkill, type McpCapability, type PresetSkill,
} from "../../api/client";
import { PlatformPresetMarket } from "../../components/admin/PlatformPresetMarket";
import { PresetKindFilter, type PresetKind } from "../../components/admin/PresetKindFilter";
import { SkillUploadModal } from "../../components/admin/SkillUploadModal";
import { buildMcpConfig, emptyMcpForm, McpFormFields } from "../../components/workbench/McpConfigFields";
import { WorkbenchIcons as Icons } from "../../components/workbench/WorkbenchIcons";
import "../../styles/sections/platform-presets.css";
import { usePlatformDetail } from "./TabPageShell";

type PresetRow = {
  id: string;
  kind: "skill" | "mcp";
  name: string;
  description?: string;
  details: string[];
  edit?: () => void;
  remove: () => Promise<unknown>;
};

export default function PlatformPresetsPage() {
  const platformId = Number(useParams().platformId);
  const { platform } = usePlatformDetail();
  if (!platform) return <p className="preset-empty">正在加载平台…</p>;
  return <PlatformPresetInventory key={platformId} platformId={platformId} platformName={platform.display_name} />;
}

function PlatformPresetInventory({ platformId, platformName }: { platformId: number; platformName: string }) {
  const [marketSkills, setMarketSkills] = useState<PresetSkill[]>([]);
  const [localSkills, setLocalSkills] = useState<LocalPlatformSkill[]>([]);
  const [servers, setServers] = useState<McpCapability[]>([]);
  const [filter, setFilter] = useState<PresetKind>("all");
  const [query, setQuery] = useState("");
  const [marketOpen, setMarketOpen] = useState(false);
  const [localDialog, setLocalDialog] = useState<"skill" | "mcp">();
  const [form, setForm] = useState(emptyMcpForm);
  const [editing, setEditing] = useState<McpCapability>();
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const manualMenu = useRef<HTMLDetailsElement>(null);

  const refresh = useCallback(async () => {
    const [skills, mcp] = await Promise.allSettled([getPlatformPresetSkills(platformId), listPlatformCapabilities(platformId)]);
    if (skills.status === "fulfilled") {
      setMarketSkills(skills.value.data.entries);
      setLocalSkills(skills.value.data.local_entries || []);
    }
    if (mcp.status === "fulfilled") setServers(mcp.value.data.mcp || []);
    const errors = [
      skills.status === "rejected" ? "预置技能读取失败" : "",
      mcp.status === "rejected" ? "预置 MCP 读取失败" : "",
    ].filter(Boolean);
    setLoadError(errors.join("，"));
    setLoading(false);
  }, [platformId]);

  useEffect(() => { void refresh(); }, [refresh]);

  async function act(action: () => Promise<unknown>) {
    setActionError("");
    setBusy(true);
    try {
      await action();
      setLocalDialog(undefined);
      await refresh();
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  function openLocal(kind: "skill" | "mcp", item?: McpCapability) {
    if (manualMenu.current) manualMenu.current.open = false;
    setActionError("");
    setEditing(item);
    setForm(item ? {
      ...emptyMcpForm, name: item.name, description: item.description, transport: item.transport, url: item.url || "",
      command: item.command?.[0] || "", args: JSON.stringify([...(item.command?.slice(1) || []), ...(item.args || [])]),
      auth: item.auth || "none", oauthScopes: item.oauth_scopes || "",
    } : emptyMcpForm);
    setLocalDialog(kind);
  }

  const upload = (file?: File) => file ? act(() => uploadPlatformBaselineSkill(platformId, file)) : Promise.resolve();

  async function uploadFolder(files: FileList | null) {
    if (!files?.length) return;
    await act(async () => {
      const archive = new JSZip();
      for (const file of Array.from(files)) archive.file(file.webkitRelativePath || file.name, file);
      const blob = await archive.generateAsync({ type: "blob" });
      await uploadPlatformBaselineSkill(platformId, new File([blob], "skills.zip"));
    });
  }

  function submitMcp(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !(form.name.trim() || form.json.trim())) return;
    void act(() => saveMcp({ ...buildMcpConfig(form), ...(editing ? { enabled: editing.enabled } : {}) }, "platform", { platformId }));
  }

  const rows: PresetRow[] = [
    ...marketSkills.map((item): PresetRow => ({
      id: item.entry_id, kind: "skill", name: item.name,
      details: ["扩展市场", "v" + item.version, ...(item.paused ? ["已暂停"] : []),
        ...(item.version !== item.current_version ? ["有更新 · v" + item.current_version] : [])],
      remove: () => removePlatformPresetSkill(platformId, item.entry_id),
    })),
    ...localSkills.map((item): PresetRow => ({
      id: item.relative_path, kind: "skill", name: item.name, description: item.description,
      details: ["手动添加"], remove: () => deletePlatformBaselineSkill(platformId, item.name),
    })),
    ...servers.map((item): PresetRow => ({
      id: item.id, kind: "mcp", name: item.name, description: item.description || item.url || item.command?.join(" "),
      details: [
        ...(item.market_source ? ["扩展市场", "v" + item.market_source.version, ...(item.market_source.modified ? ["已编辑"] : [])] : []),
        item.transport === "stdio" ? "STDIO" : "Streamable HTTP",
        ...(item.has_secrets ? ["已配置凭据"] : []),
        ...(item.enabled === false ? ["已停用"] : []),
      ],
      edit: () => openLocal("mcp", item), remove: () => deleteMcp(item.name, "platform", { platformId }),
    })),
  ];
  const match = query.trim().toLowerCase();
  const visible = rows.filter((item) => (filter === "all" || item.kind === filter)
    && [item.name, item.description].some((value) => value?.toLowerCase().includes(match)));
  const installedVersions = new Map(marketSkills.filter((item) => !item.paused).map((item) => [item.entry_id, item.version]));
  for (const item of servers) {
    if (item.market_source && item.enabled !== false) installedVersions.set(item.market_source.entry_id, item.market_source.version);
  }

  return <section className="platform-presets" aria-label="平台预置">
    <header className="presets-intro preset-inventory__intro">
      <div><h2>平台预置</h2><p>集中管理提供给 {platformName} 下所有会话的技能和 MCP。</p></div>
      <div className="preset-actions">
        <details className="preset-manual" ref={manualMenu}>
          <summary className="fm-btn outline">手动添加 <Icons.ChevronRight /></summary>
          <div className="preset-manual__menu">
            <button type="button" onClick={() => openLocal("skill")}><Icons.Sparkles />上传技能包</button>
            <button type="button" onClick={() => openLocal("mcp")}><Icons.Braces />配置 MCP 服务</button>
          </div>
        </details>
        <button type="button" className="fm-btn primary" onClick={() => {
          if (manualMenu.current) manualMenu.current.open = false;
          setMarketOpen(true);
        }}><Icons.Store />从扩展市场添加</button>
      </div>
    </header>
    <section className="preset-card preset-inventory" aria-label="已设为预置">
      <div className="preset-inventory__toolbar">
        <PresetKindFilter value={filter} onChange={setFilter} />
        <label className="market-search"><Icons.Search />
          <input type="search" aria-label="搜索预置" placeholder="搜索预置" value={query} onChange={(event) => setQuery(event.target.value)} />
        </label>
      </div>
      {loadError && <p className="preset-error" role="alert">{loadError} <button type="button" className="text-button" onClick={() => void refresh()}>重试</button></p>}
      {actionError && !localDialog && <p className="preset-error" role="alert">{actionError}</p>}
      {loading ? <p className="preset-empty" role="status">正在加载预置…</p> :
        !visible.length ? <p className="preset-empty">{match ? "没有匹配的预置" : "当前没有预置条目"}</p> :
          <ul className="preset-list">{visible.map((item) => <li className="preset-row" key={item.kind + ":" + item.id}>
            <span className={item.kind === "mcp" ? "preset-icon preset-icon--mcp" : "preset-icon"}>
              {item.kind === "mcp" ? <Icons.Braces /> : <Icons.Sparkles />}
            </span>
            <div className="preset-row__body">
              <strong>{item.name}</strong>
              {item.description && <p>{item.description}</p>}
              <div className="preset-row__meta">
                <span>{item.kind === "skill" ? "技能" : "MCP"}</span>
                {item.details.map((detail) => <span key={detail}>{detail}</span>)}
              </div>
            </div>
            <div className="preset-row__actions">
              {item.edit && <button className="preset-row__icon-button" type="button" disabled={busy}
                title="编辑" aria-label={"编辑 " + item.name} onClick={item.edit}>
                <span aria-hidden="true"><Icons.Pencil /></span>
              </button>}
              <button className="preset-row__icon-button preset-row__icon-button--remove" type="button" disabled={busy}
                title="移除预置" aria-label={"移除预置 " + item.name} onClick={() => void act(item.remove)}>
                <span aria-hidden="true"><Icons.Trash /></span>
              </button>
            </div>
          </li>)}</ul>}
    </section>
    {marketOpen && <PlatformPresetMarket platformId={platformId} installedVersions={installedVersions}
      onClose={() => setMarketOpen(false)} onInstalled={refresh} />}
    {localDialog === "skill" && createPortal(<SkillUploadModal visible busy={busy} error={actionError} platformName={platformName}
      onClose={() => setLocalDialog(undefined)} onUpload={upload} onUploadFolder={uploadFolder} />, document.body)}
    {localDialog === "mcp" && createPortal(
      <div className="capability-add-dialog__backdrop" onClick={() => !busy && setLocalDialog(undefined)}>
        <form className="capability-add-dialog" role="dialog" aria-modal="true" aria-label={editing ? "编辑 MCP 服务" : "配置 MCP 服务"}
          onClick={(event) => event.stopPropagation()} onSubmit={submitMcp}>
          <header className="capability-add-dialog__header">
            <div className="capability-add-dialog__heading">
              <span className="capability-add-dialog__icon capability-add-dialog__icon--mcp"><Icons.Braces /></span>
              <div><h4>{editing ? "编辑 MCP 服务" : "配置 MCP 服务"}</h4><p>保存为当前平台的预置 MCP。</p></div>
            </div>
            <button type="button" className="icon-button" aria-label="关闭" disabled={busy} onClick={() => setLocalDialog(undefined)}><Icons.Close /></button>
          </header>
          <div className="capability-add-dialog__body">
            <McpFormFields form={form} setForm={setForm} nameLocked={Boolean(editing)} />
            {editing && <p className="preset-help">同一服务的请求头可留空以保留原值。更换服务地址或请求头时，请重新填写所需凭据。</p>}
            {actionError && <p className="capability-add-dialog__error" role="alert">{actionError}</p>}
          </div>
          <footer className="capability-add-dialog__footer">
            <button type="submit" className="capability-add-dialog__submit" disabled={busy || !(form.name.trim() || form.json.trim())}>
              {busy ? "保存中…" : "保存预置"}
            </button>
          </footer>
        </form>
      </div>, document.body)}
  </section>;
}
