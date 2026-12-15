import { MemoryPanel } from "./MemoryPanel";
import { useState } from "react";
import { useAppPreferences, type AppLanguage, type AppTheme } from "../../i18n";

type PersonalSettingsDialogProps = {
  open: boolean;
  sessionId?: string;
  onClose: () => void;
  onLogout?: () => void;
};

const themeOptions: AppTheme[] = ["system", "light", "dark"];
const languageOptions: AppLanguage[] = ["zh-CN", "en-US"];

export function PersonalSettingsDialog({ open, onClose, onLogout, sessionId }: PersonalSettingsDialogProps) {
  const { language, setLanguage, setTheme, t, theme, themeLocked, hideReasoning, setHideReasoning, notifyOnComplete, setNotifyOnComplete, notificationsSupported, notificationPermission, inferenceTelemetry, setInferenceTelemetry } = useAppPreferences();
  const [inferenceHelpOpen, setInferenceHelpOpen] = useState(false);

  const [memory, setMemory] = useState(false);

  if (!open) return null;

  const close = () => {
    setInferenceHelpOpen(false);
    setMemory(false);
    onClose();
  };

  return (
    <div className="modal-backdrop personal-settings-backdrop" onClick={close}>
      <section className={`llm-dialog settings-dialog ${memory ? "memory-dialog" : ""}`} onClick={(e) => e.stopPropagation()}>
        <div className="settings-dialog__header">
          <h3>{t("settings.title")}</h3>
          <button type="button" className="icon-button subtle" onClick={close} aria-label={t("settings.close")}>×</button>
        </div>
        <nav className="settings-tabs" aria-label="个人设置">
          <button type="button" aria-pressed={!memory} onClick={() => setMemory(false)}>{language === "en-US" ? "General" : "通用"}</button>
          <button type="button" aria-pressed={memory} onClick={() => setMemory(true)}>{language === "en-US" ? "Memory" : "记忆与历史"}</button>
        </nav>
        {memory ? <MemoryPanel key={sessionId} sessionId={sessionId} /> : <div className="settings-dialog__body">
          {themeLocked ? null : (
            <div className="settings-row">
              <span className="settings-row__label">{t("settings.theme")}</span>
              <div className="segmented-control">
                {themeOptions.map((item) => (
                  <button key={item} type="button" className={`segment ${theme === item ? "active" : ""}`} onClick={() => setTheme(item)}>
                    {t(`theme.${item}`)}
                  </button>
                ))}
              </div>
            </div>
          )}
          <div className="settings-row">
            <span className="settings-row__label">{t("settings.language")}</span>
            <div className="segmented-control">
              {languageOptions.map((item) => (
                <button key={item} type="button" className={`segment ${language === item ? "active" : ""}`} onClick={() => setLanguage(item)}>
                  {item === "zh-CN" ? "中文" : "English"}
                </button>
              ))}
            </div>
          </div>
          <div className="settings-row">
            <span className="settings-row__label">收起思考过程</span>
            <button
              type="button"
              className={`toggle-switch ${hideReasoning ? "on" : ""}`}
              onClick={() => setHideReasoning(!hideReasoning)}
              aria-pressed={hideReasoning}
            >
              <span className="toggle-switch__thumb" />
            </button>
          </div>
          {notificationsSupported ? (
            <div className="settings-row">
              <span className="settings-row__label">
                任务完成通知
                {notificationPermission === "denied" ? (
                  <span className="settings-row__hint">浏览器已拒绝,请在浏览器设置中允许通知后重试</span>
                ) : null}
              </span>
              <button
                type="button"
                className={`toggle-switch ${notifyOnComplete ? "on" : ""}`}
                onClick={() => setNotifyOnComplete(!notifyOnComplete)}
                aria-pressed={notifyOnComplete}
              >
                <span className="toggle-switch__thumb" />
              </button>
            </div>
          ) : null}
          <div className="settings-row">
            <div className="settings-row__label settings-row__label--with-help">
              <span id="inference-setting-label">{t("settings.inferenceTelemetry")}</span>
              <button type="button" className="settings-help-button" aria-label={t("settings.inferenceTelemetryHelp")}
                aria-expanded={inferenceHelpOpen} aria-controls="inference-setting-hint"
                onClick={() => setInferenceHelpOpen(!inferenceHelpOpen)} onBlur={() => setInferenceHelpOpen(false)}
                onKeyDown={(event) => {
                  if (event.key === "Escape" && inferenceHelpOpen) {
                    event.stopPropagation();
                    setInferenceHelpOpen(false);
                  }
                }}>?</button>
              <span className="settings-help-popover" id="inference-setting-hint" hidden={!inferenceHelpOpen}>
                {t("settings.inferenceTelemetryHint")}
              </span>
            </div>
            <button type="button" role="switch" aria-checked={inferenceTelemetry}
              aria-labelledby="inference-setting-label" aria-describedby="inference-setting-hint"
              className={`toggle-switch ${inferenceTelemetry ? "on" : ""}`}
              onClick={() => setInferenceTelemetry(!inferenceTelemetry)}>
              <span className="toggle-switch__thumb" />
            </button>
          </div>
        </div>}
        {!memory && onLogout ? (
          <div className="settings-dialog__footer">
            <button type="button" className="action-button danger-ghost-btn" onClick={onLogout}>
              {t("settings.signOut")}
            </button>
          </div>
        ) : null}
      </section>
    </div>
  );
}
