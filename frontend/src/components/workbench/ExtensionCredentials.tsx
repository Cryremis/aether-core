import { useState, type FormEvent } from "react";
import { createPortal } from "react-dom";

export function ExtensionCredentials({ name, names, busy, error, onClose, onSubmit }: {
  name: string;
  names: string[];
  busy: boolean;
  error: string;
  onClose: () => void;
  onSubmit: (headers: Record<string, string>) => void;
}) {
  const [values, setValues] = useState<Record<string, string>>({});
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSubmit(Object.fromEntries(names.map((key) => [key, values[key] || ""])));
  };
  return createPortal(
    <div className="market-publish-dialog__backdrop" onClick={busy ? undefined : onClose}>
      <form className="capability-add-dialog" role="dialog" aria-modal="true" aria-label="填写 MCP 请求头"
        onClick={(event) => event.stopPropagation()} onSubmit={submit}>
        <header className="capability-add-dialog__header">
          <div className="capability-add-dialog__heading"><div><h4>填写 MCP 请求头</h4><p>{name}</p></div></div>
        </header>
        <div className="capability-add-dialog__body form-grid capability-form">
          {names.map((key) => <label className="full-width" key={key}>{key}
            <input type="password" autoComplete="new-password" required value={values[key] || ""}
              onChange={(event) => setValues({ ...values, [key]: event.target.value })} />
          </label>)}
          {error && <p className="capability-add-dialog__error" role="alert">{error}</p>}
        </div>
        <footer className="capability-add-dialog__footer">
          <button type="button" className="fm-btn outline" disabled={busy} onClick={onClose}>取消</button>
          <button type="submit" className="capability-add-dialog__submit" disabled={busy}>{busy ? "安装中…" : "安装"}</button>
        </footer>
      </form>
    </div>, document.body);
}
