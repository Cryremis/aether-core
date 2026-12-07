import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { listExtensions, publishExtension, setExtensionStatus, type ExtensionEntry } from "../api/client";
import "../styles/sections/platform-presets.css";

export default function GlobalExtensionMarketPage() {
  const [items, setItems] = useState<ExtensionEntry[]>([]);
  const [kind, setKind] = useState<"skill" | "mcp">("skill");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function refresh() {
    setItems((await listExtensions({ managed: true, market: "global" })).data);
  }

  useEffect(() => {
    void refresh().catch((reason: Error) => setError(reason.message)).finally(() => setLoading(false));
  }, []);

  async function act(action: () => Promise<void>) {
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await action();
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  const publish = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const artifact = data.get("artifact");
    if (!(artifact instanceof File) || !artifact.size) return;
    void act(async () => {
      await publishExtension({
        market: "global", kind, name: String(data.get("name")), description: String(data.get("description")),
        version: String(data.get("version")), artifact,
      });
      form.reset();
      setNotice("已发布到跨平台市场");
    });
  };

  return <main className="admin-page">
    <div className="admin-page__bg-mesh" />
    <section className="admin-page__content platform-presets">
      <Link className="admin-page__back" to="/system">‹ 返回系统管理</Link>
      <header className="presets-intro">
        <div><h2>跨平台扩展市场</h2><p>发布后，各平台可在扩展市场中按需安装。</p></div>
      </header>
      {notice && <p className="preset-help" role="status">{notice}</p>}
      {error && <p className="preset-error" role="alert">{error}</p>}
      <div className="presets-grid">
        <section className="preset-card">
          <h2>发布扩展</h2>
          <form className="preset-market-form" onSubmit={publish}>
            <label>类型<select value={kind} onChange={(event) => setKind(event.target.value === "mcp" ? "mcp" : "skill")}>
              <option value="skill">技能</option><option value="mcp">MCP</option>
            </select></label>
            <label>名称<input name="name" required maxLength={64} placeholder="例如 月报生成" /></label>
            <label>版本<input name="version" required defaultValue="1.0.0" /></label>
            <label>说明<textarea name="description" rows={3} maxLength={2000} /></label>
            <label>上传文件<input key={kind} name="artifact" type="file" required accept={kind === "skill" ? ".md,.zip" : ".json"} /></label>
            {kind === "mcp" && <p className="preset-help">可在 JSON 的 headers 中声明请求头名称，值由安装者填写。</p>}
            <div className="preset-actions"><button className="fm-btn primary" type="submit" disabled={busy}>发布</button></div>
          </form>
        </section>
        <section className="preset-card">
          <h2>已发布的扩展</h2>
          {loading ? <p className="preset-empty">正在加载…</p> : !items.length ? <p className="preset-empty">暂无跨平台扩展</p> :
            <ul className="preset-list">{items.map((item) => <li className="preset-row" key={item.entry_id}>
              <div className="preset-row__body"><strong>{item.name}</strong>
                {item.description && <p>{item.description}</p>}
                <div className="preset-row__meta"><span>{item.kind === "skill" ? "技能" : "MCP"}</span>
                  <span>v{item.current_version}</span><span>{item.status === "unlisted" ? "已下架" : "已上架"}</span></div>
              </div>
              <button className="text-button" type="button" disabled={busy}
                onClick={() => void act(() => setExtensionStatus(item, { market: "global" }))}>
                {item.status === "unlisted" ? "恢复上架" : "下架"}
              </button>
            </li>)}</ul>}
        </section>
      </div>
    </section>
  </main>;
}
