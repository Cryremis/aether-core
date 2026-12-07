import { WorkbenchIcons as Icons } from "./WorkbenchIcons";

export const emptyMcpForm = {
  name: "", description: "", transport: "streamable_http", url: "", command: "",
  args: "", env: [{ name: "", value: "" }], headers: [{ name: "", value: "" }], auth: "none", oauthScopes: "", json: "",
};

function parseMcpJson(value: string): Record<string, unknown> {
  const parsed = JSON.parse(value);
  if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") throw new Error("MCP 配置必须是 JSON 对象");
  const root = parsed as Record<string, unknown>;
  const entries = root.mcpServers == null ? [[root.name, root]] : Object.entries(root.mcpServers);
  if (entries.length !== 1) throw new Error("一次只能添加一个 MCP server");
  const [name, serverConfig] = entries[0];
  if (!serverConfig || typeof serverConfig !== "object" || Array.isArray(serverConfig)) throw new Error("MCP server 配置必须是对象");
  const server = serverConfig as Record<string, unknown>;
  const transport = String(server.transport || server.type || (server.url ? "streamable_http" : "stdio"));
  return {
    ...server,
    name: server.name || name,
    command: typeof server.command === "string" ? [server.command] : server.command ?? [],
    transport: ["http", "streamable-http", "streamableHttp"].includes(transport) ? "streamable_http" : transport,
  };
}

// McpForm 表单字段 → 后端 _validate_mcp 期望的扁平配置对象
export function buildMcpConfig(form: typeof emptyMcpForm) {
  if (form.json.trim()) return parseMcpJson(form.json);
  const stdio = form.transport === "stdio";
  const args = stdio ? form.args.trim() : "";
  const env = Object.fromEntries(form.env.filter((row) => row.name.trim()).map((row) => [row.name.trim(), row.value]));
  const headers = Object.fromEntries(form.headers.filter((row) => row.name.trim()).map((row) => [row.name.trim(), row.value]));
  return {
    name: form.name.trim(), description: form.description, transport: form.transport,
    url: stdio ? null : form.url.trim(),
    command: stdio ? [form.command.trim()].filter(Boolean) : [],
    args: args.startsWith("[") ? JSON.parse(args) : args.split(/\s+/).filter(Boolean),
    ...(stdio && Object.keys(env).length ? { env } : {}),
    ...(!stdio && Object.keys(headers).length ? { headers } : {}),
    auth: stdio ? "none" : form.auth,
    oauth_scopes: stdio ? "" : form.oauthScopes,
  };
}

export function McpFormFields({ form, setForm, allowCredentials = true, nameLocked = false }: { form: typeof emptyMcpForm; setForm: (form: typeof emptyMcpForm) => void; allowCredentials?: boolean; nameLocked?: boolean }) {
  const updateRow = (key: "env" | "headers", index: number, field: "name" | "value", value: string) => {
    const rows = form[key].map((row, rowIndex) => rowIndex === index ? { ...row, [field]: value } : row);
    setForm({ ...form, [key]: rows });
  };
  const addRow = (key: "env" | "headers") => setForm({ ...form, [key]: [...form[key], { name: "", value: "" }] });
  const removeRow = (key: "env" | "headers", index: number) => setForm({ ...form, [key]: form[key].filter((_, rowIndex) => rowIndex !== index) });
  return <div className="form-grid capability-form">
    {!nameLocked && <details className="full-width mcp-json-import" open={form.json.trim() ? true : undefined}>
      <summary>从 JSON 导入</summary>
      <label>标准 MCP JSON<textarea rows={4} placeholder={'{"mcpServers":{"docs":{"url":"http://mcp.example.com/mcp"}}}'}
        value={form.json} onChange={(event) => setForm({ ...form, json: event.target.value })} /></label>
    </details>}
    {!form.json.trim() && <>
      <label>名称<input readOnly={nameLocked} placeholder="例如 内部知识库" value={form.name}
        onChange={(event) => setForm({ ...form, name: event.target.value })} /></label>
      <label>说明<input placeholder="一句话说明用途" value={form.description}
        onChange={(event) => setForm({ ...form, description: event.target.value })} /></label>
      <label>传输<select value={form.transport} onChange={(event) => setForm({ ...form, transport: event.target.value })}>
        <option value="streamable_http">Streamable HTTP</option><option value="stdio">STDIO</option>
      </select></label>
      {form.transport === "stdio" ? <>
        <label>命令<input placeholder="例如 npx" value={form.command}
          onChange={(event) => setForm({ ...form, command: event.target.value })} /></label>
        <label className="full-width">参数<input placeholder='例如 ["-y", "server"]' value={form.args}
          onChange={(event) => setForm({ ...form, args: event.target.value })} /></label>
        {allowCredentials && <KeyValueRows label="环境变量" rows={form.env}
          onChange={(index, field, value) => updateRow("env", index, field, value)}
          onAdd={() => addRow("env")} onRemove={(index) => removeRow("env", index)} />}
      </> : <>
        <label>HTTP / HTTPS 地址<input placeholder="http://mcp.example.com/mcp" value={form.url}
          onChange={(event) => setForm({ ...form, url: event.target.value })} /></label>
        <label>认证<select value={form.auth} onChange={(event) => setForm({ ...form, auth: event.target.value })}>
          <option value="none">无 / 请求头</option><option value="oauth">OAuth 2.1</option>
        </select></label>
        {form.auth === "oauth" && <label>OAuth scopes<input placeholder="逗号分隔，可留空" value={form.oauthScopes}
          onChange={(event) => setForm({ ...form, oauthScopes: event.target.value })} /></label>}
        <KeyValueRows readOnlyValues={!allowCredentials} label={allowCredentials ? "请求头" : "安装时填写的请求头"} rows={form.headers}
          onChange={(index, field, value) => updateRow("headers", index, field, value)}
          onAdd={() => addRow("headers")} onRemove={(index) => removeRow("headers", index)} />
      </>}
    </>}
  </div>;
}

/* 键值行编辑：环境变量 / 请求头，行可增删 */
function KeyValueRows({ readOnlyValues, label, rows, onChange, onAdd, onRemove }: { readOnlyValues?: boolean; label: string; rows: { name: string; value: string }[]; onChange: (index: number, field: "name" | "value", value: string) => void; onAdd: () => void; onRemove: (index: number) => void }) {
  return <div className="kv-rows full-width">
    <div className="kv-rows__header"><strong>{label}</strong><button type="button" className="text-button" onClick={onAdd}>添加一行</button></div>
    {rows.map((row, index) => <div className="kv-row" key={`${label}-${index}`}>
      <input aria-label={`${label}名称`} placeholder="名称" value={row.name} onChange={(event) => onChange(index, "name", event.target.value)} />
      <input aria-label={`${label}值`} type="password" autoComplete="new-password" disabled={readOnlyValues} placeholder="值" value={row.value} onChange={(event) => onChange(index, "value", event.target.value)} />
      <button type="button" className="kv-row__remove" aria-label={`删除${label}行`} title="删除此行" onClick={() => onRemove(index)}><Icons.Trash /></button>
    </div>)}
  </div>;
}
