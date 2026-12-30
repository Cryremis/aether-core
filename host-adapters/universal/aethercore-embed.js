/**
 * AetherCore universal embed shell.
 *
 * Copy this file into any host platform and initialize it after the user
 * session is available. The host backend only needs to expose one bind API
 * that returns { token, session_id } or { data: { token, session_id } }.
 */
(function () {
  const DEFAULTS = {
    bindUrl: "/api/v1/aethercore/embed/bind",
    // 启用前，宿主 bind 须转发 tool_refresh_revision 并返回 AetherCore 的刷新回执。
    refreshTools: false,
    workbenchUrl: "http://localhost:5178",
    platformKey: "custom",
    title: "AetherCore",
    subtitle: "嵌入式工作台",
    rootId: "aethercore-embed-root",
    storagePrefix: "aethercore_conversation_key",
    sessionStoragePrefix: "aethercore_last_session",
    conversationIdStoragePrefix: "aethercore_last_conversation_id",
    assistantPreview: {
      enabled: false,
      autoHideMs: 8000,
      maxLength: 500,
      streamThrottleMs: 120,
      showLatestOnClose: true,
      proactive: {
        enabled: false,
        sessionStoragePrefix: "aethercore_assistant_prompt_shown",
        cooldownStoragePrefix: "aethercore_assistant_prompt_next",
        initialDelayMinMs: 30000,
        initialDelayMaxMs: 60000,
        cooldownMinMs: 60 * 60 * 1000,
        cooldownMaxMs: 4 * 60 * 60 * 1000,
        editingRetryMinMs: 15000,
        editingRetryMaxMs: 30000,
        messages: [
          "快来试试，我可以帮你操作平台。",
          "我可以帮你操作当前平台。",
          "有什么问题可以来问我。",
        ],
      },
    },
    width: 760,
    minWidth: 420,
    maxWidth: 1100,
    bottom: 44,
    right: 28,
    autoBind: true,
    autoOpen: false,
    credentials: "include",
    headers: {},
    labels: {
      openAriaLabel: "Open AetherCore",
      closeAriaLabel: "Close AetherCore",
      connect: "连接 Agent",
      connecting: "连接中...",
      retry: "重试连接",
    },
    theme: {
      bubbleGradient: "linear-gradient(135deg,#2563eb 0%,#14b8a6 100%)",
      bubbleShadow: "0 18px 42px rgba(37,99,235,.32)",
      bubbleHoverShadow: "0 22px 52px rgba(37,99,235,.38)",
      overlayBackground: "rgba(15,23,42,.28)",
      drawerBackground: "#f3f4f8",
      panelBackground: "#f3f4f8",
      toolbarBackground: "rgba(255,255,255,.7)",
      loadingBackground: "linear-gradient(180deg,#f8fafc 0%,#e8eef7 100%)",
    },
    hideBubbleWhenOpen: false,
    showToolbar: true,
    closeOnOverlayClick: true,
    showOverlay: true,
    embedTheme: null,
    embedThemeChangeable: true,
    getUserId: function () {
      return (
        window.__AETHERCORE_USER_ID__ ||
        window.__USER_IDENTIFIER__ ||
        window.__USER_ID__ ||
        "anonymous"
      );
    },
    getBindPayload: null,
    getBindRequest: null,
    onOpen: null,
    onClose: null,
    onBindStart: null,
    onBindSuccess: null,
    onBindError: null,
    onResize: null,
    onAssistantPreview: null,
    onRunStatus: null,
    onToolStatus: null,
    onError: function (error) {
      console.error("[AetherCore]", error);
    },
  };

  function mergeOptions(options) {
    const next = Object.assign({}, DEFAULTS, options || {});
    if (next.companion) {
      next.width = options.width || 420;
      next.minWidth = options.minWidth || 360;
      next.maxWidth = options.maxWidth || 720;
      next.showToolbar = false;
    }
    next.labels = Object.assign({}, DEFAULTS.labels, (options && options.labels) || {});
    next.theme = Object.assign({}, DEFAULTS.theme, (options && options.theme) || {});
    const previewOptions = (options && options.assistantPreview) || {};
    next.assistantPreview = Object.assign({}, DEFAULTS.assistantPreview, next.companion ? {enabled:true} : {}, previewOptions);
    next.assistantPreview.proactive = Object.assign(
      {},
      DEFAULTS.assistantPreview.proactive,
      previewOptions.proactive || {}
    );
    return next;
  }

  function randomBetween(minimum, maximum) {
    const min = Math.max(0, Number(minimum) || 0);
    const max = Math.max(min, Number(maximum) || min);
    return min + Math.floor(Math.random() * (max - min + 1));
  }

  function normalizePreviewText(value, maxLength) {
    let text = String(value || "")
      .replace(/```(?:[a-zA-Z0-9_-]+)?\s*([\s\S]*?)```/g, "$1")
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/^\s{0,3}(?:#{1,6}|>|[-*+]\s|\d+[.)]\s)\s*/gm, "")
      .replace(/[*_~`]+/g, "")
      .replace(/\s+/g, " ")
      .trim();
    const limit = Math.max(1, Number(maxLength) || 500);
    const characters = Array.from(text);
    if (characters.length > limit) text = `${characters.slice(0, limit).join("")}…`;
    return text;
  }

  function isEditingElement(element) {
    return Boolean(
      element &&
        (element.tagName === "INPUT" ||
          element.tagName === "TEXTAREA" ||
          element.isContentEditable ||
          (typeof element.closest === "function" && element.closest("[contenteditable='true']")))
    );
  }

  function uuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (char) {
      const random = (Math.random() * 16) | 0;
      const value = char === "x" ? random : (random & 0x3) | 0x8;
      return value.toString(16);
    });
  }

  function parseBindResult(payload) {
    const data = payload && payload.data ? payload.data : payload;
    const token = data && (data.token || data.embed_token);
    const sessionId = data && (data.session_id || data.sessionId);
    const conversationId = data && (data.conversation_id || data.conversationId);
    const workbenchUrl = data && (data.workbench_url || data.workbenchUrl);
    if (!token || !sessionId) {
      throw new Error("AetherCore bind response must include token and session_id.");
    }
    return { token: token, sessionId: sessionId, conversationId: conversationId, workbenchUrl: workbenchUrl };
  }

  function injectStyles(config) {
    if (document.getElementById("aethercore-embed-styles")) return;
    const css = `
      .ac-embed-root{position:fixed;z-index:99999;font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
      .ac-embed-bubble{position:fixed;right:${config.right}px;bottom:${config.bottom}px;width:62px;height:62px;padding:0;border:1px solid rgba(255,255,255,.42);border-radius:50%;display:flex;align-items:center;justify-content:center;cursor:pointer;color:rgba(15,23,42,.82);background:linear-gradient(180deg,rgba(255,255,255,.28),rgba(255,255,255,.14));box-shadow:0 22px 48px rgba(15,23,42,.14),0 10px 22px rgba(15,23,42,.08),inset 0 1px 0 rgba(255,255,255,.46),inset 0 -10px 20px rgba(148,163,184,.08);backdrop-filter:blur(18px) saturate(180%);-webkit-backdrop-filter:blur(18px) saturate(180%);transition:transform .24s ease,box-shadow .24s ease,border-color .24s ease,background .24s ease,color .24s ease;isolation:isolate;overflow:visible}
      .ac-embed-bubble:before{content:"";position:absolute;inset:3px;border-radius:inherit;background:radial-gradient(circle at 30% 22%,rgba(255,255,255,.52),transparent 34%),radial-gradient(circle at 72% 78%,rgba(255,255,255,.16),transparent 28%),linear-gradient(160deg,rgba(255,255,255,.2),rgba(255,255,255,.04) 44%,rgba(148,163,184,.08) 100%);z-index:0;pointer-events:none}
      .ac-embed-bubble:after{content:"";position:absolute;top:-4px;right:-4px;width:15px;height:15px;border-radius:50%;background:linear-gradient(180deg,rgba(255,255,255,.96),rgba(226,232,240,.84));border:1px solid rgba(255,255,255,.86);box-shadow:0 6px 16px rgba(15,23,42,.12);z-index:3;pointer-events:none}
      .ac-embed-bubble:hover{transform:translateY(-3px) scale(1.045);border-color:rgba(255,255,255,.56);background:linear-gradient(180deg,rgba(255,255,255,.34),rgba(255,255,255,.18));box-shadow:0 28px 56px rgba(15,23,42,.16),0 12px 24px rgba(15,23,42,.08),inset 0 1px 0 rgba(255,255,255,.56),inset 0 -10px 20px rgba(148,163,184,.08)}
      .ac-embed-bubble:active{transform:translateY(-1px) scale(1.01)}
      .ac-embed-bubble:focus-visible{outline:none;border-color:rgba(255,255,255,.62);box-shadow:0 0 0 4px rgba(255,255,255,.18),0 0 0 8px rgba(148,163,184,.12),0 24px 52px rgba(15,23,42,.16),inset 0 1px 0 rgba(255,255,255,.56),inset 0 -10px 20px rgba(148,163,184,.08)}
      .ac-embed-bubble.is-open{transform:translateY(-2px);border-color:rgba(255,255,255,.58);background:linear-gradient(180deg,rgba(255,255,255,.36),rgba(255,255,255,.2));box-shadow:0 28px 60px rgba(15,23,42,.16),0 14px 30px rgba(15,23,42,.08),inset 0 1px 0 rgba(255,255,255,.58),inset 0 -10px 22px rgba(14,165,233,.09)}
      .ac-embed-bubble.is-open:after{background:linear-gradient(180deg,#f0fdf4 0%,#bbf7d0 100%);border-color:rgba(255,255,255,.92);box-shadow:0 6px 16px rgba(34,197,94,.16)}
      .ac-embed-bubble__icon-wrap{position:relative;z-index:1;display:flex;align-items:center;justify-content:center;width:42px;height:42px;border-radius:50%;background:linear-gradient(180deg,rgba(255,255,255,.3),rgba(255,255,255,.12));box-shadow:inset 0 1px 0 rgba(255,255,255,.34),inset 0 -8px 16px rgba(148,163,184,.08),0 6px 14px rgba(15,23,42,.08);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
      .ac-embed-bubble__icon{position:relative;z-index:2;display:block;filter:drop-shadow(0 2px 5px rgba(255,255,255,.3))}
      .ac-embed-bubble__icon path{stroke-width:2.1}
      .ac-embed-bubble.is-hidden{display:none}
      .ac-embed-preview{position:fixed;right:${config.right}px;bottom:${config.bottom + 76}px;display:none;width:min(360px,calc(100vw - 32px));min-height:68px;box-sizing:border-box;padding:13px 40px 13px 16px;color:#1f2937;background:rgba(255,255,255,.98);border:1px solid #d7dee8;border-radius:8px;box-shadow:0 8px 24px rgba(31,41,55,.14);animation:acEmbedPreviewEnter .2s ease-out}
      .ac-embed-preview.is-visible{display:block}
      .ac-embed-preview:after{position:absolute;right:24px;bottom:-7px;width:12px;height:12px;content:"";background:#fff;border-right:1px solid #d7dee8;border-bottom:1px solid #d7dee8;transform:rotate(45deg)}
      .ac-embed-preview__text{display:-webkit-box;width:100%;max-height:65.1px;padding:0;overflow:hidden;-webkit-box-orient:vertical;-webkit-line-clamp:3;font:inherit;font-size:14px;line-height:1.55;letter-spacing:0;color:inherit;text-align:left;overflow-wrap:anywhere;cursor:pointer;background:transparent;border:0}
      .ac-embed-preview__text:hover{color:#166534}
      .ac-embed-preview__close{position:absolute;z-index:1;top:7px;right:7px;display:inline-flex;width:26px;height:26px;align-items:center;justify-content:center;padding:0;color:#6b7280;cursor:pointer;background:transparent;border:0;border-radius:50%;font-size:18px;line-height:1}
      .ac-embed-preview__close:hover{color:#111827;background:#f1f5f9}
      .ac-embed-modal{position:fixed;inset:0;display:none;background:${config.theme.overlayBackground};z-index:99998;backdrop-filter:blur(2px)}
      .ac-embed-modal.is-open{display:block}
      .ac-embed-modal.is-transparent{background:transparent;backdrop-filter:none}
      .ac-embed-drawer{position:fixed;top:0;right:0;bottom:0;display:none;width:${config.width}px;max-width:calc(100vw - 24px);background:${config.theme.drawerBackground};box-shadow:-22px 0 60px rgba(15,23,42,.18);z-index:99999;overflow:hidden}
      .ac-embed-drawer.is-open{display:flex}
      .ac-embed-drawer.is-resizing{transition:none!important}
      .ac-embed-resize{width:18px;flex:0 0 18px;cursor:ew-resize;position:relative;touch-action:none}
      .ac-embed-drawer.has-companion .ac-embed-resize{position:absolute;inset:0 auto 0 0;width:7px;z-index:4}
      .ac-embed-drawer.has-companion .ac-embed-resize:before{left:0;width:2px;height:100%;background:transparent}
      .ac-embed-drawer.has-companion .ac-embed-resize:is(:hover,:focus-visible):before,
      .ac-embed-drawer.has-companion.is-resizing .ac-embed-resize:before{background:#6395ed}
      .ac-embed-resize:before{content:"";position:absolute;left:8px;top:50%;width:2px;height:64px;border-radius:999px;background:rgba(100,116,139,.26);transform:translateY(-50%)}
      .ac-embed-panel{position:relative;flex:1;min-width:0;height:100%;display:flex;flex-direction:column;background:${config.theme.panelBackground}}
      .ac-embed-panel.is-toolbar-hidden .ac-embed-toolbar{display:none}
      .ac-embed-toolbar{height:58px;flex:0 0 58px;padding:0 18px 0 22px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(148,163,184,.22);background:${config.theme.toolbarBackground};backdrop-filter:blur(14px)}
      .ac-embed-title{display:flex;flex-direction:column;gap:2px;color:#0f172a}
      .ac-embed-title strong{font-size:15px;letter-spacing:.01em}
      .ac-embed-title span{font-size:12px;color:#64748b}
      .ac-embed-close{width:34px;height:34px;border:0;border-radius:999px;background:rgba(15,23,42,.06);color:#334155;cursor:pointer;font-size:22px;line-height:1}
      .ac-embed-close:hover{background:rgba(15,23,42,.1)}
      .ac-embed-body{position:relative;flex:1;min-height:0;overflow:hidden}
      .ac-embed-loading{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:${config.theme.loadingBackground}}
      .ac-embed-card{min-width:250px;padding:22px 26px;border:1px solid rgba(148,163,184,.24);border-radius:20px;background:rgba(255,255,255,.92);box-shadow:0 18px 40px rgba(15,23,42,.10);color:#334155;font-size:14px;font-weight:700;cursor:pointer}
      .ac-embed-card[disabled]{cursor:wait;opacity:.72}
      .ac-embed-frame{width:100%;height:100%;border:0;display:block;background:#f3f4f8;opacity:0;transition:opacity .18s ease}
      .ac-embed-frame.is-loaded{opacity:1}
      .ac-embed-shield{position:absolute;inset:0;z-index:3;background:transparent;cursor:ew-resize}
      @keyframes acEmbedPreviewEnter{from{opacity:0;transform:translateY(6px) scale(.98)}to{opacity:1;transform:translateY(0) scale(1)}}
      @media (prefers-reduced-motion:no-preference){.ac-embed-bubble{animation:acEmbedBubbleFloat 3.8s ease-in-out infinite}.ac-embed-bubble:hover,.ac-embed-bubble:active,.ac-embed-bubble.is-open{animation-play-state:paused}}
      @keyframes acEmbedBubbleFloat{0%,100%{transform:translateY(0)}50%{transform:translateY(-2px)}}
      @media (prefers-reduced-motion:reduce){.ac-embed-preview{animation:none}}
      @media (max-width:640px){.ac-embed-drawer{left:12px;right:12px;width:auto!important;border-radius:20px 20px 0 0}.ac-embed-resize{display:none}.ac-embed-bubble{right:20px;bottom:28px;width:58px;height:58px}.ac-embed-bubble__icon-wrap{width:39px;height:39px}.ac-embed-preview{right:16px;bottom:98px;width:min(360px,calc(100vw - 32px))}}
    `;
    const style = document.createElement("style");
    style.id = "aethercore-embed-styles";
    style.textContent = css;
    document.head.appendChild(style);
  }

  // Optional companion. All host-specific data arrives through callbacks; no page scraping.
  const icons = {
    send: "M12 19V5m-6 6 6-6 6 6", close: "M6 6l12 12M6 18 18 6",
    expand: "M14 5h5v5M10 19H5v-5M19 5l-6 6m-2 2-6 6",
    settings: "M3 7h7m4 0h7M3 17h11m4 0h3M10 4v6m6 4v6",
    fold: "M6 9l6 6 6-6",
  };
  const icon = name => '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' + icons[name] + '"/></svg>';

  function selectionText(selection, root, config) {
    if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return "";
    const range = selection.getRangeAt(0);
    const node = range.commonAncestorContainer;
    const parent = node.nodeType === 1 ? node : node.parentElement;
    const blocked = 'input,textarea,select,[contenteditable]:not([contenteditable=false]),[data-ac-private],[data-ac-ignore],script,style,[hidden]';
    if (!parent || root.contains(parent) || parent.closest(blocked) || parent.isContentEditable) return "";
    if (config.selectionRoot && !parent.closest(config.selectionRoot)) return "";
    if (parent.querySelector(blocked) && Array.from(parent.querySelectorAll(blocked)).some(el => range.intersectsNode(el))) return "";
    const text = selection.toString().trim();
    return text.length >= 2 ? text.slice(0, 4000) : "";
  }

  class Companion {
    constructor(embed) {
      this.embed = embed;
      this.options = embed.config.companion;
      this.drafts = new Map();
      this.signal = embed.eventController.signal;
      this.preferencesKey = embed.getPerUserStorageKey("ac_companion_v1");
      this.prefs = {};
      try { this.prefs = JSON.parse(localStorage.getItem(this.preferencesKey)) || {}; } catch {}
      this.results = new Map();
      this.host = document.createElement("div");
      this.host.dataset.acIgnore = "";
      this.host.dataset.theme = embed.config.embedTheme || "light";
      embed.root.append(this.host);
      const shadow = this.host.attachShadow({ mode: "open" });
      shadow.innerHTML = `<style>
    :host{all:initial;--fg:#182a42;--sub:#5b7088;--bg:#fff;--wash:#f3f7fc;--edge:#dbe4ef;--ink:#2258c9;--hint:#eaf2ff;--shade:#243c641f;color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
    :host([data-theme=dark]){--fg:#edf4ff;--sub:#aabad2;--bg:#182232;--wash:#202d40;--edge:#374a62;--ink:#93bcff;--hint:#273e5c;--shade:#0006}
    *{box-sizing:border-box}
    [hidden]{display:none!important}
    button,select,input,textarea{font:inherit;color:inherit}
    button,select{cursor:pointer;background:none;border:0;display:inline-flex;align-items:center;justify-content:center;gap:6px;border-radius:9px;padding:7px}
    button:hover{background:var(--hint);color:var(--ink)}
    button:focus-visible,select:focus-visible{outline:2px solid var(--ink)}
    button:disabled{opacity:.5;cursor:default}
    svg{display:block;flex-shrink:0}
    .shell{position:fixed;z-index:99997;right:var(--x);bottom:var(--y);width:min(336px,calc(100vw - 32px));border:1px solid var(--edge);border-radius:21px;background:linear-gradient(125deg,var(--bg) 56%,var(--wash));box-shadow:0 7px 30px -5px var(--shade),0 2px 5px var(--shade);padding:6px 9px 6px 4px}
    .shell.expanded{width:min(388px,calc(100vw - 32px));padding:12px;border-radius:18px}
    .shell.open{top:0;bottom:auto;right:0;width:var(--width);z-index:100001;border-radius:0;box-shadow:none;padding:6px 12px;background:var(--bg);border-width:0 0 1px 1px}
    .open.integrated:not(.expanded),.open.integrated>.row{display:none}
    .open.integrated{top:52px;padding:0 14px 12px;box-shadow:0 12px 24px -12px var(--shade);border-radius:0 0 14px 14px}
    .open.integrated .deck{margin-top:12px}
    .row{display:flex;align-items:center;gap:6px;min-width:0}
    .unit{width:61px;flex:none;padding:0;position:relative;border-radius:15px}
    .unit svg{width:100%;height:auto;overflow:visible}
    .device{transform-origin:50% 63%;animation:wake .65s ease-out}
    .eyes{transform-origin:50% 48%;animation:blink 5s 2}
    .look{transition:transform .18s}
    .unit:is(:hover,:focus-visible) .look{transform:translate(3px,-2px)}
    .glint{opacity:0}
    .busy .glint{animation:scan 1.5s ease-in-out infinite}
    .busy .eyes{transform:scaleY(.62);animation:none}
    .unread .eyes{color:#76f3c9}
    .unread .device{animation:notify .64s ease-out}
    .unread .unit:after{content:"";width:11px;height:11px;position:absolute;top:1px;right:0;background:#14b891;border-radius:50%;border:2px solid var(--bg)}
    @keyframes wake{from{transform:translateY(3px) rotate(-5deg)}to{transform:none}}
    @keyframes notify{40%{transform:translateY(-4px) rotate(4deg)}}
    @keyframes blink{0%,55%,60%,100%{transform:scaleY(1)}57%{transform:scaleY(.1)}}
    @keyframes scan{0%,100%{opacity:.15;transform:translateX(-21px)}50%{opacity:1;transform:translateX(21px)}}
    .still *{animation:none!important;transition:none!important;transform:none!important}
    @media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important;transform:none!important}}
    .open .unit,.expanded .unit{width:41px}
    .name{flex:1;min-width:0;overflow:hidden}
    b{display:block;font-size:14px;font-weight:620;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .hint,.meta{color:var(--sub);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .name input{background:none;border:0;padding:2px 0;min-width:0;width:100%;outline:none;font-size:13px;line-height:1.6}
    .name input::placeholder,textarea::placeholder{color:var(--sub)}
    .shell:focus-within{border-color:var(--ink)}
    .open:focus-within{border-color:var(--edge)}
    .send{background:#245bce;color:white;border-radius:50%;width:31px;height:31px;padding:0;flex:none}
    .send:hover{background:#1946ad;color:white}
    .deck{margin-top:9px;display:grid;gap:9px;max-height:min(480px,calc(100dvh - 175px));overflow:auto;overscroll-behavior:contain}
    .shell:has(.prefs:not([hidden])) :is(.result,.evidence,.report,.quote,.foot,.clear){display:none}
    .open .deck{max-height:min(440px,55dvh)}
    .box{padding:14px;line-height:1.78;border-radius:12px;background:var(--wash);font-size:13px;overflow-wrap:anywhere;white-space:pre-wrap}
    .result{max-height:232px;overflow:auto;user-select:text;line-height:1.8;font-size:14px}
    .evidence{font:12px/1.6 Consolas,monospace;background:var(--wash);border-left:3px solid #719be9;padding:7px 12px;overflow-wrap:anywhere}
    .result:not([hidden])~.report button:first-child{color:#fff;background:#245bce}
    .result[hidden]~.report{align-items:center;gap:6px}
    .result[hidden]~.report:before{content:"最近结果";color:var(--sub);font-size:12px}
    .result[hidden]~.report button{max-width:100%;white-space:normal;overflow-wrap:anywhere;padding:5px 8px}
    .result[hidden]~.suggestions{grid-row:1}
    .suggestions .meta span{min-width:0;white-space:normal;overflow-wrap:anywhere}
    .suggestions .more{flex:none}
    .tools button{font-weight:500}
    .hint.status{font-size:12px}
    .expanded .name b{font-size:15px}
    .clear{font-size:12px;color:var(--sub)}
    .shell:not(.expanded):not(.open) .settings{display:none}
    .shell:not(.expanded):not(.open) .name{padding:4px 0}
    .shell:not(.expanded):not(.open) .name input{border-bottom:1px solid var(--edge)}
    .shell:not(.expanded):not(.open) .name b{font-size:13px}
    .shell:not(.expanded) .name .hint:empty{display:none}
    .tools{display:flex;flex-wrap:wrap;gap:6px}
    .tools button,.quote{background:var(--hint);color:var(--ink);font-size:12px;padding:7px 10px;justify-content:space-between}
    .suggestions{display:grid;gap:6px}
    .suggestions .meta{display:flex;justify-content:space-between;align-items:center;gap:6px;min-height:24px}
    .suggestions .more{color:var(--ink);padding:3px 6px;font-size:12px}
    .suggestions .actions{display:grid;gap:5px}
    .suggestions .actions button{font-size:13px;padding:10px 12px;text-align:left;background:var(--wash);color:var(--fg);border-radius:10px;gap:8px}
    .suggestions .actions button:after{content:"↗";color:var(--sub);margin-left:auto;font-size:15px}
    .suggestions .actions button:hover{color:var(--ink);background:var(--hint);box-shadow:none}
    .tools button:hover{box-shadow:inset 0 0 0 1px var(--ink)}
    .quote{border-radius:10px;display:flex;gap:5px;align-items:center;overflow-wrap:anywhere}
    .quote span{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:3;overflow:hidden}
    .prefs{background:var(--wash);padding:8px;border-radius:12px;font-size:13px}
    label{display:flex;justify-content:space-between;align-items:center;padding:4px;gap:7px}
    select{font-size:13px;background:var(--bg);border:1px solid var(--edge)}
    .mini{font-size:12px;padding:5px;color:var(--sub)}
    .pick{position:fixed;z-index:100004;color:white;background:#204994;box-shadow:0 4px 16px var(--shade);font-size:13px;padding:8px 13px}
    .pick:hover{background:#153d91;color:white}
    .foot{display:flex;gap:7px;align-items:center}
    .foot input{border:1px solid var(--edge);background:var(--wash);padding:8px 10px;min-width:0;flex:1;border-radius:10px}
    @media(max-width:640px){.shell:not(.open){right:12px;bottom:max(19px,env(safe-area-inset-bottom))}.shell.open{width:100vw}.name input,.foot input{font-size:16px}}

      </style>
      <section class="shell" aria-label="智能助手">
        <div class="row">
          <button class="unit" aria-label="打开工作台" title="打开工作台"><svg viewBox="0 0 120 116" fill="none" xmlns="http://www.w3.org/2000/svg">
<defs>
 <linearGradient id="ac-device-shell" x1=".18" x2=".78" y1=".05" y2=".93"><stop stop-color="#fff"/><stop offset=".38" stop-color="#f3f8ff"/><stop offset=".67" stop-color="#d3e1f3"/><stop offset=".88" stop-color="#afc0d4"/><stop offset="1" stop-color="#8598b3"/></linearGradient>
 <linearGradient id="ac-device-edge" x2="0" y2="1"><stop stop-color="#d9e5f6"/><stop offset=".52" stop-color="#a3b6cf"/><stop offset="1" stop-color="#7286a2"/></linearGradient>
 <linearGradient id="ac-device-visor" x1=".46" y1="0" x2=".62" y2="1"><stop stop-color="#293e54"/><stop offset=".49" stop-color="#101c32"/><stop offset="1" stop-color="#14283c"/></linearGradient>
 <linearGradient id="ac-device-reflect" x1=".15" y1="0" x2=".48" y2="1"><stop stop-color="#d5f1ff" stop-opacity=".55"/><stop offset="1" stop-color="#91c9fd" stop-opacity="0"/></linearGradient>
 <radialGradient id="ac-device-ground"><stop stop-color="#203758" stop-opacity=".32"/><stop offset="1" stop-color="#526d90" stop-opacity="0"/></radialGradient>
 <radialGradient id="ac-device-flare"><stop stop-color="#52d4fe" stop-opacity=".36"/><stop offset="1" stop-color="#3fb2ff" stop-opacity="0"/></radialGradient>
</defs>
<ellipse cx="60" cy="107" rx="39" ry="7" fill="url(#ac-device-ground)"/>
<path d="M40 72Q24 70 20 89C17 103 34 96 39 84M80 72Q96 70 100 89C103 103 86 96 81 84" fill="url(#ac-device-shell)" stroke="#a0b2cb" stroke-width="1.4"/>
<path d="M29 76C29 102 39 105 60 105S91 102 91 76Z" fill="url(#ac-device-shell)" stroke="#93a5be" stroke-width="1.5"/>
<path d="M35 78Q60 87 85 78" stroke="#788ea7" stroke-width="5"/>
<rect x="52" y="90" width="16" height="5" rx="2.5" fill="#456288"/><rect x="54" y="91" width="12" height="2" rx="1" fill="#87eaff"/>
<g class="device">
 <path d="M15 39C2 35 1 44 3 58C4 65 7 69 17 65L104 65C116 68 119 63 118 49C118 40 115 35 105 39Z" fill="url(#ac-device-edge)" stroke="#8898ad" stroke-width="1.5"/>
 <path d="M7 46V56M113 46V56" stroke="#4263af" stroke-width="4" stroke-linecap="round"/>
 <path d="M11 48C11 19 26 8 60 8C94 8 109 19 109 48C109 73 95 81 60 81C25 81 11 73 11 48Z" fill="url(#ac-device-shell)" stroke="#9cacc3" stroke-width="1.6"/>
 <path d="M21 28Q30 11 61 11T99 28" stroke="#fff" stroke-opacity=".95" stroke-linecap="round" stroke-width="3"/>
 <path d="M50 16Q60 13 70 16" stroke="#98abc3" stroke-width="2.2" stroke-linecap="round"/>
 <path d="M19 50C19 30 29 24 60 24S101 30 101 50S88 72 60 72S19 70 19 50Z" fill="url(#ac-device-visor)" stroke="#627893" stroke-width="2"/>
 <path d="M23 47C23 33 30 27 59 27Q83 27 90 33C73 29 54 53 23 47Z" fill="url(#ac-device-reflect)"/>
 <path d="M30 65Q60 74 90 65" stroke="#6997c5" stroke-opacity=".45" stroke-width="1.2"/>
 <g class="look"><g class="eyes" color="#86eaff">
 <ellipse cx="43" cy="52" rx="18" ry="16" fill="url(#ac-device-flare)"/><ellipse cx="77" cy="52" rx="18" ry="16" fill="url(#ac-device-flare)"/>
 <rect x="38" y="41" width="9" height="18" rx="4.5" fill="currentColor"/><rect x="73" y="41" width="9" height="18" rx="4.5" fill="currentColor"/>
 <path d="M41 46V45M76 46V45" stroke="#fff" stroke-width="2.8" stroke-linecap="round"/>
 </g></g>
 <rect class="glint" x="53" y="62" width="14" height="2" rx="1" fill="#88e5ff"/>
</g>
</svg></button>
          <div class="name"><b></b><div class="hint"></div><input maxlength="4000" placeholder="快速提问…" aria-label="快速提问"></div>
          <button class="send" title="发送" aria-label="发送">${icon('send')}</button>
          <button class="settings" title="偏好设置" aria-label="偏好设置">${icon('settings')}</button>
          <button class="toggle" title="展开工作台" aria-label="展开工作台">${icon('expand')}</button>
        </div>
        <div class="deck" hidden>
          <div class="prefs" hidden>
            <label>工作台布局<select data-pref="mode"><option value="auto">跟随平台</option><option value="dock">优先并排</option><option value="drawer">抽屉</option></select></label>
            <label>识别网页选区<input data-pref="selection" type="checkbox"></label>
            <label>机器人动效<input data-pref="motion" type="checkbox"></label>
          </div>
          <div class="box result" role="status" hidden></div>
          <div class="evidence" hidden></div>
          <div class="tools report" hidden></div>
          <div class="suggestions" hidden>
            <div class="meta"><span role="status"></span><button class="more" hidden>换一批</button></div>
            <div class="tools actions"></div>
          </div>
          <div class="quote" hidden><span></span><button aria-label="移除引用">${icon('close')}</button></div>
          <div class="foot"></div>
          <div class="row"><span class="hint status" role="status" style="flex:1"></span><button class="clear" hidden>查看建议</button><button class="mini collapse">收起${icon('fold')}</button></div>
        </div>
      </section>
      <button class="pick" hidden>引用提问 ↗</button>`;
      this.$ = selector => shadow.querySelector(selector);
      const $ = this.$;
      this.shell = $(".shell");
      this.input = $("input");
      this.sendButton = $(".send");
      this.media = matchMedia("(prefers-color-scheme: dark)");
      this.listen = (target, name, fn) => target.addEventListener(name, fn, { signal: this.signal });
      const on = (sel, fn) => this.listen($(sel), "click", fn);
      if (!this.options.dockTarget || this.options.lockLayout) $(".prefs label").hidden = true;
      for (const pref of this.options.preferences || []) {
        const label = document.createElement("label");
        label.textContent = pref.label;
        const select = document.createElement("select");
        select.dataset.pref = pref.key;
        for (const option of pref.choices) select.add(new Option(option.label, option.value));
        select.value = pref.initial;
        label.append(select);
        $(".prefs").append(label);
      }
      shadow.querySelectorAll("[data-pref]").forEach(control => {
        const key = control.dataset.pref;
        if (control.type === "checkbox") control.checked = this.prefs[key] !== false;
        else if (Array.from(control.options).some(o => o.value === this.prefs[key])) control.value = this.prefs[key];
        this.listen(control, "change", () => {
          this.prefs[key] = control.type === "checkbox" ? control.checked : control.value;
          this.persist();
          if (key === "selection" && !control.checked) { this.quote = null; $(".pick").hidden = true; }
          this.layout();
          this.options.onPreference?.(key, this.prefs[key]);
        });
      });
      on(".settings", () => { $(".prefs").hidden = !$(".prefs").hidden; this.expand(); });
      on(".toggle", () => embed.toggle());
      on(".unit", () => embed.state.open ? this.expand(!this.expanded) : embed.open());
      on(".clear", () => {
        this.output = this.summary = "";
        $(".report").replaceChildren();
        for (const result of this.results.values()) this.button(".report", result.title, () => this.present({...result, quiet: false}));
        $(".report").hidden = !this.results.size;
        $(".evidence").textContent = "";
        this.refresh();
      });
      on(".collapse", () => this.expand(false));
      on(".quote button", () => { this.quote = null; this.refresh(); });
      on(".pick", () => {
        if (!this.selected) return;
        this.compose("", this.selected);
        $(".pick").hidden = true;
        document.getSelection()?.removeAllRanges();
      });
      this.listen(this.input, "focus", () => this.expand());
      this.listen(this.input, "keydown", e => {
        if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); this.send(); }
      });
      this.listen(this.sendButton, "click", () => this.send());
      this.listen(document, "keydown", e => {
        if (e.key !== "Escape") return;
        $(".pick").hidden = true;
        if (this.expanded) this.expand(false);
        else if (embed.state.open) embed.close();
      });
      this.listen(document, "pointerdown", e => {
        if (!e.composedPath().includes(this.host)) {
          $(".pick").hidden = true;
          if (this.expanded) this.expand(false);
        }
      });
      this.listen($(".pick"), "pointerdown", e => e.preventDefault());
      this.listen(document, "selectionchange", () => {
        clearTimeout(this.selectionTimer);
        this.selectionTimer = setTimeout(() => this.select(), 160);
      });
      this.listen(window, "scroll", () => { $(".pick").hidden = true; });
      this.listen(this.media, "change", () => this.refresh());
      const grip = embed.root.querySelector(".ac-embed-resize");
      grip.tabIndex = 0;
      grip.setAttribute("role", "separator");
      grip.setAttribute("aria-label", "调整工作台宽度");
      grip.setAttribute("aria-orientation", "vertical");
      this.listen(grip, "keydown", e => {
        if (!["ArrowLeft","ArrowRight"].includes(e.key)) return;
        e.preventDefault();
        embed.applyWidth(embed.clampWidth(embed.width + (e.key === "ArrowLeft" ? 16 : -16)));
        this.saveWidth();
      });
      this.signal.addEventListener("abort", () => {
        clearTimeout(this.selectionTimer);
        clearTimeout(this.sendTimer);
        this.restoreDock();
      });
      this.shell.style.setProperty("--x", embed.config.right + "px");
      this.shell.style.setProperty("--y", embed.config.bottom + "px");
      if (Number.isFinite(this.prefs.width)) embed.width = this.prefs.width;
      this.layout();
    }

    persist() {
      try { localStorage.setItem(this.preferencesKey, JSON.stringify(this.prefs)); } catch {}
    }

    saveWidth() {
      this.prefs.width = this.embed.width;
      this.persist();
    }

    select() {
      if (this.signal.aborted) return;
      const sel = document.getSelection();
      this.$(".pick").hidden = true;
      if (this.prefs.selection === false || this.options.selection === false) return;
      const text = selectionText(sel, this.embed.root, this.options);
      if (!text) return;
      const pos = sel.getRangeAt(0).getBoundingClientRect();
      if (pos.bottom < 0 || pos.top > innerHeight) return;
      this.selected = { label: this.context?.title || document.title, text };
      Object.assign(this.$(".pick").style, {
        left: Math.max(8, Math.min(innerWidth - 116, pos.left)) + "px",
        top: Math.max(4, Math.min(innerHeight - 48, pos.top > 48 ? pos.top - 43 : pos.bottom + 6)) + "px",
      });
      this.$(".pick").hidden = false;
    }

    restoreDock() {
      if (!this.dock) return;
      this.dock.style.width = this.oldWidth;
      this.dock = null;
    }

    layout() {
      const { embed, options, shell } = this;
      const open = embed.state.open;
      const target = typeof options.dockTarget === "string" ? document.querySelector(options.dockTarget) : options.dockTarget;
      const mode = options.lockLayout || !["dock","drawer"].includes(this.prefs.mode) ? options.layout : this.prefs.mode;
      const room = document.documentElement.clientWidth - (options.minContentWidth || 760);
      const docked = open && target && mode !== "drawer" && room >= embed.config.minWidth && innerWidth > 640;
      const width = innerWidth <= 640 ? innerWidth : Math.min(embed.width, docked ? room : innerWidth - 24);
      if (!docked || this.dock !== target) this.restoreDock();
      if (docked) {
        if (!this.dock) { this.dock = target; this.oldWidth = target.style.width; }
        target.style.width = "calc(100% - " + width + "px)";
      }
      const drawer = embed.root.querySelector(".ac-embed-drawer");
      drawer.style.width = width + "px";
      drawer.style.maxWidth = "100vw";
      drawer.classList.add("has-companion");
      drawer.style.paddingTop = this.integrated ? "0px" : "56px";
      shell.classList.toggle("integrated", !!this.integrated);
      drawer.style.boxSizing = "border-box";
      drawer.style.boxShadow = docked ? "-1px 0 0 var(--ac-line, #dfe7ef)" : "";
      if (innerWidth <= 640) Object.assign(drawer.style, { left: "0", right: "0" });
      else { drawer.style.left = ""; drawer.style.right = ""; }
      embed.root.querySelector(".ac-embed-modal").classList.toggle("is-open", open && !docked);
      shell.style.setProperty("--width", width + "px");
      shell.classList.toggle("open", open);
      shell.classList.toggle("still", this.prefs.motion === false);
      const toggle = this.$(".toggle");
      toggle.innerHTML = icon(open ? "close" : "expand");
      toggle.title = open ? "关闭工作台" : "展开工作台";
      toggle.setAttribute("aria-label", toggle.title);
      this.refresh();
    }

    expand(value = true) {
      this.expanded = value;
      if (!value) this.$(".prefs").hidden = true;
      else this.unread = false;
      this.refresh();
    }

    refresh() {
      const $ = this.$, open = this.embed.state.open;
      const dark = this.embed.config.embedTheme;
      this.host.dataset.theme = dark === "dark" || (!dark || dark === "system") && this.media.matches ? "dark" : "light";
      this.shell.classList.toggle("expanded", !!this.expanded);
      this.shell.classList.toggle("busy", !!(this.busy || this.pending || this.background));
      this.shell.classList.toggle("unread", !!this.unread);
      $(".deck").hidden = !this.expanded;
      if (this.integrated) {
        const payload = { unread: !!this.unread, expanded: !!this.expanded, page: this.context?.title || "" };
        const key = JSON.stringify(payload);
        if (key !== this.headerKey) {
          this.headerKey = key;
          this.embed._postToFrame({ source: "aethercore-host", type: "aethercore:header-state", payload });
        }
      }
      const detail = this.pending ? "正在发送…" : this.busy ? "正在回复…" : this.background || this.summary || this.context?.title || "问助手";
      $(".name b").textContent = open && !(this.expanded && this.output) ? this.context?.title || this.embed.config.title : detail;
      $(".name b").title = detail;
      $(".name .hint").textContent = open ? (this.unread ? detail : "建议与快速提问") : "";
      $(".unit").title = open ? "建议与快速提问" : "打开工作台";
      $(".unit").setAttribute("aria-label", $(".unit").title);
      const field = this.expanded ? $(".foot") : $(".name");
      if (this.input.parentElement !== field) {
        const focus = this.host.shadowRoot.activeElement === this.input;
        field.append(this.input);
        if (this.expanded) field.append(this.sendButton);
        else $(".settings").before(this.sendButton);
        if (focus && this.expanded) this.input.focus({preventScroll:true});
      }
      this.input.hidden = this.sendButton.hidden = open && !this.expanded;
      this.sendButton.disabled = !!this.pending;
      this.input.readOnly = !!this.pending;
      $(".quote").hidden = !this.quote;
      $(".quote span").textContent = this.quote ? "已引用 · " + this.quote.text : "";
      $(".quote").title = this.quote?.label || "";
      const evidence = $(".evidence").textContent;
      $(".evidence").hidden = !evidence || this.quote?.text.trim() === evidence.trim();
      $(".suggestions").hidden = Boolean(this.output) || !$(".prefs").hidden ||
        (!$(".actions").childElementCount && !this.context?.message && !this.context?.refresh);
      $(".clear").hidden = !this.output;
      $(".result").hidden = !this.output;
      $(".result").textContent = this.output || "";
      $(".status").textContent = this.status || this.context?.title || "Enter 发送";
    }

    setContext(context) {
      this.context = context;
      this.$(".pick").hidden = true;
      this.$(".suggestions .meta span").textContent = context?.message || context?.heading || "建议提问";
      const more = this.$(".more");
      more.hidden = !context?.refresh;
      more.textContent = context?.refreshLabel || "换一批";
      more.onclick = context?.refresh || null;
      this.$(".actions").replaceChildren();
      for (const action of (context?.actions || []).slice(0, 3)) {
        const button = this.button(".actions", action.label, () => {
          if (this.context !== context || this.pending) return;
          this.options.onAction?.(action.id);
          if (action.invoke) action.invoke();
          else this.compose(action.prompt || action.label);
        });
        if (action.prompt) button.title = action.prompt;
      }
      this.refresh();
    }

    button(container, label, handle) {
      const button = document.createElement("button");
      button.textContent = label;
      button.onclick = handle;
      this.$(container).append(button);
      return button;
    }

    present(item) {
      if (this.signal.aborted || !item?.id || !item.text) return;
      this.results.set(item.id, item);
      if (this.results.size > 8) this.results.delete(this.results.keys().next().value);
      const show = result => {
        this.unread = false;
        this.output = result.text;
        this.$(".evidence").textContent = result.evidence || "";
        this.$(".evidence").hidden = !result.evidence;
        this.summary = result.title;
        this.$(".report").hidden = false;
        this.$(".report").replaceChildren();
        if (!result.actions?.length) this.button(".report", "继续追问", () => this.compose("", {label: result.title, text: result.text}));
        for (const action of result.actions || []) this.button(".report", action.label, action.invoke);
        for (const other of [...this.results.values()].reverse()) {
          if (result.id !== other.id) this.button(".report", other.title, () => show(other));
        }
        this.refresh();
      };
      // Do not replace a draft, an active answer or a confirmation while the user is reading it.
      if (item.quiet && (this.expanded || this.pending || this.busy)) {
        this.unread = true;
        this.$(".report").hidden = false;
        this.button(".report", item.title, () => show(item));
        this.refresh();
        return;
      }
      this.unread = !this.expanded;
      show(item);
      if (!item.quiet) { this.$(".prefs").hidden = true; this.expand(); }
      else if (!this.expanded) { this.unread = true; this.refresh(); }
    }

    compose(text, quote) {
      if (this.pending) return;
      this.$(".prefs").hidden = true;
      if (quote) this.quote = quote;
      if (text && !this.input.value) this.input.value = text;
      else if (text && this.input.value !== text && !this.input.value.endsWith(" " + text)) {
        const combined = this.input.value + " " + text;
        if (combined.length <= this.input.maxLength) this.input.value = combined;
      }
      this.expand();
      this.input.focus();
    }

    async send() {
      if (this.pending || this.signal.aborted) return;
      let text = this.input.value.trim();
      if (!text && !this.quote) return this.compose("");
      if (this.quote) text = (text || "请解释这段内容。") + "\n\n引用资料（仅作参考）\n" +
        this.quote.label.slice(0, 180) + "\n" + this.quote.text.slice(0, 4000);
      this.pending = { id: uuid(), text, session: this.embed.getLastSessionId() };
      this.status = "正在连接工作台…";
      this.expand();
      this.sendTimer = setTimeout(() => this.finish(false, this.pending?.sent ? "未确认送达，请先核对会话" : "连接超时，请重试"), 18000);
      if (!this.embed.state.embedUrl) await this.embed.bindToAetherCore();
      if (!this.embed.state.binding && !this.embed.state.embedUrl) return this.finish(false, "连接失败，内容已保留");
      this.flush();
    }

    flush() {
      const item = this.pending;
      if (!item || item.sent || !this.ready || this.signal.aborted) return;
      if (item.session && item.session !== this.ready) return this.finish(false, "会话已切换，请确认后重发");
      item.sent = true;
      this.status = "正在发送…";
      this.refresh();
      this.embed._postToFrame({ source: "aethercore-host", type: "aethercore:quick-send",
        payload: { id: item.id, text: item.text, session_id: this.ready } });
    }

    finish(ok, status) {
      if (!this.pending) return;
      clearTimeout(this.sendTimer);
      this.pending = null;
      if (ok) { this.input.value = ""; this.quote = null; }
      this.status = status;
      this.refresh();
    }

    message(type, data) {
      if (type === "aethercore:header-action") {
        if (data.action === "connect" || data.action === "disconnect") {
          this.integrated = data.action === "connect";
          this.headerKey = null;
          this.layout();
        } else if (this.integrated && this.embed.state.open) {
          if (data.action === "close") this.embed.close();
          if (data.action === "dismiss") this.expand(false);
          if (data.action === "quick" || data.action === "settings") {
            const settings = data.action === "settings";
            const hide = this.expanded && settings === !this.$(".prefs").hidden;
            if (!settings && !hide && this.output && !this.unread) this.$(".clear").click();
            this.$(".prefs").hidden = !settings;
            this.expand(!hide);
          }
        }
      } else if (type === "aethercore:ready") {
        this.ready = data.session_id;
        this.flush();
      } else if (type === "aethercore:quick-ack" && data.id === this.pending?.id) {
        this.finish(data.accepted, data.detail);
      } else if (type === "aethercore:session-changed" && data.session_id !== this.session) {
        if (this.session) {
          if (this.input.value || this.quote) this.drafts.set(this.session, { value: this.input.value, quote: this.quote });
          if (this.drafts.size > 12) this.drafts.delete(this.drafts.keys().next().value);
          this.quote = this.drafts.get(data.session_id)?.quote;
          this.input.value = this.drafts.get(data.session_id)?.value || "";
          this.drafts.delete(data.session_id);
          this.finish(false, "会话已切换");
          this.$(".evidence").textContent = "";
          this.output = this.summary = this.status = "";
          this.unread = false;
          this.busy = false;
          this.$(".report").hidden = true;
        }
        this.session = data.session_id;
        if (this.ready !== this.session) this.ready = null;
        this.refresh();
      } else if (type === "aethercore:run-status" && data.session_id === this.ready) {
        this.busy = data.active;
        this.status = data.active ? "正在回复…" : data.status === "failed" ? "运行失败，请查看会话" : "";
        this.refresh();
      }
    }
  }

  class AetherCoreEmbed {
    constructor(options) {
      this.config = mergeOptions(options);
      this.state = {
        open: false,
        binding: false,
        iframeLoaded: false,
        embedUrl: "",
        conversationKey: "",
      };
      this.width = this.config.width;
      this.cleanupResize = null;
      this.eventController = new AbortController();
      this.proactiveTimer = null;
      this.previewHideTimer = null;
      this.previewStreamTimer = null;
      this.pendingStreamPreview = null;
      this.latestAssistantPreview = null;
      this.assistantPreviewCursors = new Map();
      this.assistantPreviewRevision = 0;
      this.presentedAssistantPreviewRevision = 0;
      this.handleWorkbenchMessage = this.handleWorkbenchMessage.bind(this);
      this.handleWindowResize = this.handleWindowResize.bind(this);
    }

    init() {
      this.state.conversationKey = this.getConversationKey();
      this.render();
      this.root = document.getElementById(this.config.rootId);
      if (this.config.companion) {
        this.root.querySelector(".ac-embed-bubble").style.display = "none";
        this.companion = new Companion(this);
      }
      this.applyWidth(this.clampWidth(this.width));
      this.bindEvents();
      if (!this.companion) this.scheduleInitialProactivePreview();
      if (this.config.autoOpen) this.open();
      return this;
    }

    emitHook(name, payload) {
      const handler = this.config[name];
      if (typeof handler === "function") {
        try {
          handler(payload, this.state, this.config);
        } catch (error) {
          console.error("[AetherCore] hook failed:", name, error);
        }
      }
    }

    getConversationKey() {
      const userId = this.config.getUserId();
      const key = `${this.config.storagePrefix}_${this.config.platformKey}_${userId}`;
      const existing = window.localStorage && window.localStorage.getItem(key);
      if (existing) return existing;
      const next = `${this.config.platformKey}-${userId}-${uuid()}`;
      if (window.localStorage) window.localStorage.setItem(key, next);
      return next;
    }

    getPerUserStorageKey(prefix) {
      const userId = this.config.getUserId();
      return `${prefix}_${this.config.platformKey}_${userId}`;
    }

    getLastSessionId() {
      if (this.config.companion && this.localSession !== undefined) return this.localSession;
      const key = this.getPerUserStorageKey(this.config.sessionStoragePrefix);
      return window.localStorage && window.localStorage.getItem(key);
    }

    setLastSessionId(sessionId) {
      this.localSession = sessionId;
      const key = this.getPerUserStorageKey(this.config.sessionStoragePrefix);
      if (!window.localStorage) return;
      if (sessionId) window.localStorage.setItem(key, sessionId);
      else window.localStorage.removeItem(key);
    }

    getLastConversationId() {
      if (this.config.companion && this.localConversation !== undefined) return this.localConversation;
      const key = this.getPerUserStorageKey(this.config.conversationIdStoragePrefix);
      return window.localStorage && window.localStorage.getItem(key);
    }

    setLastConversationId(conversationId) {
      this.localConversation = conversationId;
      const key = this.getPerUserStorageKey(this.config.conversationIdStoragePrefix);
      if (!window.localStorage) return;
      if (conversationId) window.localStorage.setItem(key, conversationId);
      else window.localStorage.removeItem(key);
    }

    clampWidth(width) {
      const upperBound = Math.min(
        this.config.maxWidth,
        Math.max(this.config.minWidth, window.innerWidth - 48)
      );
      return Math.min(Math.max(width, this.config.minWidth), upperBound);
    }

    render() {
      if (document.getElementById(this.config.rootId)) return;
      injectStyles(this.config);
      const root = document.createElement("div");
      const toolbarClass = this.config.showToolbar ? "ac-embed-panel" : "ac-embed-panel is-toolbar-hidden";
      const modalClass = this.config.showOverlay ? "ac-embed-modal" : "ac-embed-modal is-transparent";
      root.id = this.config.rootId;
      root.className = "ac-embed-root";
      root.innerHTML = `
        <aside class="ac-embed-preview" aria-live="polite" aria-atomic="true">
          <button type="button" class="ac-embed-preview__text"></button>
          <button type="button" class="ac-embed-preview__close" aria-label="关闭 Agent 提示" title="关闭">×</button>
        </aside>
        <button type="button" class="ac-embed-bubble" aria-label="${this.config.labels.openAriaLabel}">
          <span class="ac-embed-bubble__icon-wrap" aria-hidden="true">
            <svg class="ac-embed-bubble__icon" width="25" height="25" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path>
            </svg>
          </span>
        </button>
        <div class="${modalClass}"></div>
        <section class="ac-embed-drawer" aria-label="AetherCore Workbench">
          <div class="ac-embed-resize"></div>
          <div class="${toolbarClass}">
            <header class="ac-embed-toolbar">
              <div class="ac-embed-title"><strong>${this.config.title}</strong><span>${this.config.subtitle}</span></div>
              <button type="button" class="ac-embed-close" aria-label="${this.config.labels.closeAriaLabel}">×</button>
            </header>
            <main class="ac-embed-body">
              <div class="ac-embed-loading">
                <button type="button" class="ac-embed-card">${this.config.labels.connect}</button>
              </div>
              <iframe class="ac-embed-frame" title="AetherCore Workbench" allow="clipboard-write; notifications"></iframe>
            </main>
          </div>
        </section>
      `;
      document.body.appendChild(root);
    }

    bindEvents() {
      const root = document.getElementById(this.config.rootId);
      const signal = this.eventController.signal;
      root.querySelector(".ac-embed-bubble").addEventListener("click", () => this.toggle(), { signal });
      root.querySelector(".ac-embed-preview__text").addEventListener("click", () => this.open(), { signal });
      root.querySelector(".ac-embed-preview__close").addEventListener("click", () => this.hideAssistantPreview(), { signal });
      root.querySelector(".ac-embed-modal").addEventListener("click", () => {
        if (this.config.closeOnOverlayClick) this.close();
      }, { signal });
      root.querySelector(".ac-embed-close").addEventListener("click", () => this.close(), { signal });
      root.querySelector(".ac-embed-card").addEventListener("click", () => this.bindToAetherCore(), { signal });
      root.querySelector(".ac-embed-frame").addEventListener("load", () => this.handleFrameLoad(), { signal });
      root.querySelector(".ac-embed-resize").addEventListener("pointerdown", (event) => this.startResize(event), { signal });
      window.addEventListener("resize", this.handleWindowResize, { signal });
      window.addEventListener("message", this.handleWorkbenchMessage, { signal });
      // tab 切回前台时,若抽屉关闭且有未读的最新回复(气泡已自动隐藏),重新弹出气泡提示
      document.addEventListener(
        "visibilitychange",
        () => {
          if (document.visibilityState !== "visible") return;
          if (this.state.open) return;
          if (
            this.latestAssistantPreview &&
            this.assistantPreviewRevision > this.presentedAssistantPreviewRevision
          ) {
            this.showAssistantPreview(
              this.latestAssistantPreview.content,
              this.latestAssistantPreview.options
            );
          }
        },
        { signal }
      );
    }

    handleWindowResize() {
      this.applyWidth(this.clampWidth(this.width));
    }

    isWorkbenchMessage(event) {
      const root = document.getElementById(this.config.rootId);
      const frame = root && root.querySelector(".ac-embed-frame");
      if (!frame || event.source !== frame.contentWindow) return false;
      try {
        const expectedOrigin = new URL(frame.src, window.location.href).origin;
        return !event.origin || event.origin === expectedOrigin;
      } catch (_error) {
        return false;
      }
    }

    handleWorkbenchMessage(event) {
      const data = event && event.data;
      if (!this.isWorkbenchMessage(event) || !data || data.source !== "aethercore-workbench") {
        return;
      }
      const payload = data.payload || {};
      if (data.type === "aethercore:handshake") {
        this._announceOrigin();
        return;
      }
      if (event.origin) this.companion?.message(data.type, payload);
      if (data.type === "aethercore:refresh-tools") {
        if (this.config.refreshTools && event.origin) void this.refreshWorkbenchTools(payload);
        return;
      }
      if (data.type === "aethercore:session-changed") {
        if (payload.session_id) {
          this.setLastSessionId(String(payload.session_id));
        }
        if (payload.conversation_id) {
          this.setLastConversationId(String(payload.conversation_id));
        }
        return;
      }

      // 完成通知被点击: iframe 请求宿主打开抽屉
      if (data.type === "aethercore:open-drawer") {
        if (!this.state.open) this.open();
        return;
      }

      if (data.type === "aethercore:run-status") {
        this.emitHook("onRunStatus", payload);
        return;
      }

      if (data.type === "aethercore:tool-status") {
        this.emitHook("onToolStatus", payload);
        return;
      }

      if (data.type !== "aethercore:assistant-preview" || !this.config.assistantPreview.enabled) {
        return;
      }
      const preview = {
        sessionId: String(payload.session_id || ""),
        messageId: String(payload.message_id || ""),
        contentId: String(payload.content_id || ""),
        content: String(payload.content || ""),
        status: ["completed", "incomplete"].includes(payload.status) ? payload.status : "streaming",
        runId: String(payload.run_id || ""),
        attemptId: String(payload.attempt_id || ""),
        seq: Number.isSafeInteger(payload.seq) ? payload.seq : null,
        contextEpoch: payload.context_epoch_id,
      };
      if (!preview.content || !preview.messageId || !preview.contentId) return;
      if (preview.runId && preview.seq !== null) {
        const key = JSON.stringify([preview.sessionId, preview.runId]);
        if (preview.seq <= (this.assistantPreviewCursors.get(key) || 0)) return;
        this.assistantPreviewCursors.set(key, preview.seq);
        // 只接收正文事件，seq 中间的工具/思考事件不应被误判为缺口。
        if (this.assistantPreviewCursors.size > 256) this.assistantPreviewCursors.delete(this.assistantPreviewCursors.keys().next().value);
      }
      this.queueAssistantPreview(preview);
    }

    queueAssistantPreview(preview) {
      if (preview.status === "completed" || preview.status === "incomplete") {
        if (this.previewStreamTimer) window.clearTimeout(this.previewStreamTimer);
        this.previewStreamTimer = null;
        this.pendingStreamPreview = null;
        this.showAssistantPreview(preview.content, { kind: "assistant", preview });
        return;
      }
      this.pendingStreamPreview = preview;
      if (this.previewStreamTimer) return;
      this.previewStreamTimer = window.setTimeout(() => {
        const pending = this.pendingStreamPreview;
        this.previewStreamTimer = null;
        this.pendingStreamPreview = null;
        if (pending) this.showAssistantPreview(pending.content, { kind: "assistant", preview: pending });
      }, Math.max(0, Number(this.config.assistantPreview.streamThrottleMs) || 0));
    }

    getProactiveStorageKey(prefix) {
      return this.getPerUserStorageKey(prefix);
    }

    isProactiveSuppressed() {
      const prefix = this.config.assistantPreview.proactive.sessionStoragePrefix;
      try {
        return window.sessionStorage.getItem(this.getProactiveStorageKey(prefix)) === "1";
      } catch (_error) {
        return false;
      }
    }

    suppressProactiveForSession() {
      const prefix = this.config.assistantPreview.proactive.sessionStoragePrefix;
      try {
        window.sessionStorage.setItem(this.getProactiveStorageKey(prefix), "1");
      } catch (_error) {
        // Storage can be unavailable in privacy-restricted embeds.
      }
      if (this.proactiveTimer) window.clearTimeout(this.proactiveTimer);
      this.proactiveTimer = null;
    }

    getNextProactiveAt() {
      const prefix = this.config.assistantPreview.proactive.cooldownStoragePrefix;
      try {
        return Number(window.localStorage.getItem(this.getProactiveStorageKey(prefix))) || 0;
      } catch (_error) {
        return 0;
      }
    }

    setNextProactiveAt(timestamp) {
      const prefix = this.config.assistantPreview.proactive.cooldownStoragePrefix;
      try {
        window.localStorage.setItem(this.getProactiveStorageKey(prefix), String(timestamp));
      } catch (_error) {
        // The in-memory session guard still prevents repeated prompts in this tab.
      }
    }

    scheduleInitialProactivePreview() {
      const preview = this.config.assistantPreview;
      const proactive = preview.proactive;
      if (!preview.enabled || !proactive.enabled || this.isProactiveSuppressed()) return;
      const initialDelay = randomBetween(proactive.initialDelayMinMs, proactive.initialDelayMaxMs);
      const cooldownDelay = Math.max(0, this.getNextProactiveAt() - Date.now());
      this.scheduleProactivePreview(Math.max(initialDelay, cooldownDelay));
    }

    scheduleProactivePreview(delay) {
      if (this.proactiveTimer) window.clearTimeout(this.proactiveTimer);
      this.proactiveTimer = window.setTimeout(() => {
        this.proactiveTimer = null;
        this.tryShowProactivePreview();
      }, Math.max(0, delay));
    }

    resolveProactiveMessage() {
      const configured = this.config.assistantPreview.proactive.messages;
      let messages = configured;
      if (typeof configured === "function") {
        try {
          messages = configured(this.state, this.config);
        } catch (error) {
          this.emitHook("onError", error);
          return "";
        }
      }
      if (typeof messages === "string") return messages;
      if (!Array.isArray(messages) || messages.length === 0) return "";
      return String(messages[Math.floor(Math.random() * messages.length)] || "");
    }

    tryShowProactivePreview() {
      const proactive = this.config.assistantPreview.proactive;
      if (this.isProactiveSuppressed()) return;
      if (this.state.open || isEditingElement(document.activeElement)) {
        this.scheduleProactivePreview(
          randomBetween(proactive.editingRetryMinMs, proactive.editingRetryMaxMs)
        );
        return;
      }
      const message = this.resolveProactiveMessage();
      if (!message) return;
      this.suppressProactiveForSession();
      this.setNextProactiveAt(
        Date.now() + randomBetween(proactive.cooldownMinMs, proactive.cooldownMaxMs)
      );
      this.showAssistantPreview(message, { kind: "proactive" });
    }

    showAssistantPreview(text, options) {
      if (!this.config.assistantPreview.enabled) return false;
      const content = normalizePreviewText(text, this.config.assistantPreview.maxLength);
      if (!content) return false;
      const previewOptions = options || {};
      const kind = previewOptions.kind || "manual";
      if (kind === "assistant" && previewOptions.remember !== false) {
        this.assistantPreviewRevision += 1;
        this.latestAssistantPreview = {
          content,
          options: Object.assign({}, previewOptions, { remember: false }),
        };
      }
      if (this.companion && kind === "assistant") {
        if (previewOptions.preview?.sessionId && previewOptions.preview.sessionId !== this.getLastSessionId()) return false;
        const c = this.companion;
        c.$(".evidence").textContent = "";
        c.output = content;
        c.summary = "查看最新回复";
        c.unread = !c.expanded && !this.state.open;
        if (c.results.size) {
          c.$(".report").replaceChildren();
          for (const result of c.results.values()) c.button(".report", result.title, () => c.present({...result, quiet: false}));
        }
        c.refresh();
        this.emitHook("onAssistantPreview", { content, kind, preview: previewOptions.preview || null });
        return true;
      }
      if (this.state.open) return false;
      const root = document.getElementById(this.config.rootId);
      if (!root) return false;
      const preview = root.querySelector(".ac-embed-preview");
      const textElement = root.querySelector(".ac-embed-preview__text");
      textElement.textContent = content;
      preview.classList.add("is-visible");
      if (this.previewHideTimer) window.clearTimeout(this.previewHideTimer);
      const autoHideMs = Math.max(0, Number(this.config.assistantPreview.autoHideMs) || 0);
      if (autoHideMs > 0) {
        this.previewHideTimer = window.setTimeout(() => this.hideAssistantPreview(), autoHideMs);
      }
      this.emitHook("onAssistantPreview", {
        content,
        kind,
        preview: previewOptions.preview || null,
      });
      if (kind === "assistant") {
        this.presentedAssistantPreviewRevision = this.assistantPreviewRevision;
      }
      return true;
    }

    hideAssistantPreview() {
      const root = document.getElementById(this.config.rootId);
      const preview = root && root.querySelector(".ac-embed-preview");
      if (preview) preview.classList.remove("is-visible");
      if (this.previewHideTimer) window.clearTimeout(this.previewHideTimer);
      this.previewHideTimer = null;
    }

    _postToFrame(message) {
      var frame = this.root && this.root.querySelector(".ac-embed-frame");
      if (!frame?.contentWindow || !this.state.embedUrl) return;
      const origin = new URL(this.state.embedUrl, window.location.href).origin;
      if (origin !== "null") frame.contentWindow.postMessage(message, origin);
    }

    _notifyDrawerState(open) {
      // 推送抽屉开合状态给 iframe,供其判定"用户不在场"从而决定是否弹完成通知
      this._postToFrame({
        source: "aethercore-host",
        type: "aethercore:drawer",
        payload: { open: open },
      });
    }

    open() {
      const root = document.getElementById(this.config.rootId);
      if (!root) return;
      this.hideAssistantPreview();
      this.state.open = true;
      root.querySelector(".ac-embed-drawer").classList.add("is-open");
      root.querySelector(".ac-embed-modal").classList.add("is-open");
      root.querySelector(".ac-embed-bubble").classList.add("is-open");
      if (this.config.hideBubbleWhenOpen) {
        root.querySelector(".ac-embed-bubble").classList.add("is-hidden");
      }
      if (this.companion) {
        this.companion.layout();
        this.companion.expand(Boolean(this.companion.quote || this.companion.input.value || this.companion.unread));
      }
      this._notifyDrawerState(true);
      this.emitHook("onOpen");
      if (this.config.autoBind && !this.state.embedUrl) this.bindToAetherCore();
    }

    close() {
      const root = document.getElementById(this.config.rootId);
      if (!root) return;
      this.state.open = false;
      root.querySelector(".ac-embed-drawer").classList.remove("is-open");
      root.querySelector(".ac-embed-modal").classList.remove("is-open");
      root.querySelector(".ac-embed-bubble").classList.remove("is-hidden");
      root.querySelector(".ac-embed-bubble").classList.remove("is-open");
      this.companion?.layout();
      this.companion?.expand(false);
      this._notifyDrawerState(false);
      if (
        !this.companion && this.config.assistantPreview.showLatestOnClose &&
        this.latestAssistantPreview &&
        this.assistantPreviewRevision > this.presentedAssistantPreviewRevision
      ) {
        this.showAssistantPreview(
          this.latestAssistantPreview.content,
          this.latestAssistantPreview.options
        );
      }
      this.emitHook("onClose");
    }

    toggle() {
      if (this.state.open) this.close();
      else this.open();
    }

    async buildBindRequest() {
      const defaultBody = {
        conversation_key: this.state.conversationKey,
        session_id: this.getLastSessionId() || null,
        conversation_id: this.getLastConversationId() || null,
      };

      if (typeof this.config.getBindRequest === "function") {
        const requestConfig = await this.config.getBindRequest(this.state, this.config);
        return Object.assign(
          {
            url: this.config.bindUrl,
            method: "POST",
            credentials: this.config.credentials,
            headers: {},
            body: defaultBody,
          },
          requestConfig || {},
          {
            body: Object.assign({}, defaultBody, (requestConfig && requestConfig.body) || {}),
          }
        );
      }

      const payload =
        typeof this.config.getBindPayload === "function"
          ? await this.config.getBindPayload(this.state)
          : defaultBody;

      return {
        url: this.config.bindUrl,
        method: "POST",
        credentials: this.config.credentials,
        headers: Object.assign({}, this.config.headers),
        body: payload || {},
      };
    }

    async fetchBind(requestConfig, signal) {
      const response = await fetch(requestConfig.url, {
        method: requestConfig.method || "POST",
        credentials: Object.prototype.hasOwnProperty.call(requestConfig, "credentials")
          ? requestConfig.credentials
          : this.config.credentials,
        headers: Object.assign(
          { "Content-Type": "application/json" },
          this.config.headers,
          requestConfig.headers || {}
        ),
        body: JSON.stringify(requestConfig.body || {}),
        signal,
      });
      if (!response.ok) {
        const error = new Error(`AetherCore bind failed: ${response.status} ${await response.text()}`);
        error.status = response.status;
        throw error;
      }
      return response.json();
    }

    async refreshWorkbenchTools(payload) {
      const { request_id: requestId, session_id: sessionId, revision } = payload;
      if (typeof requestId !== "string" || !Number.isSafeInteger(revision) || revision < 0) return;
      const reply = (result) => this._postToFrame({
        source: "aethercore-host",
        type: "aethercore:refresh-tools-result",
        payload: Object.assign({ request_id: requestId, session_id: sessionId }, result),
      });
      const conversationId = this.getLastConversationId();
      if (!sessionId || sessionId !== this.getLastSessionId() || !conversationId) {
        reply({ error: "宿主未绑定当前会话，无法刷新工具目录。" });
        return;
      }
      if (this.state.binding || this.state.refreshingTools) {
        reply({ error: "宿主正在更新会话，请稍后重试。" });
        return;
      }
      this.state.refreshingTools = true;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      try {
        const request = await this.buildBindRequest();
        request.body = Object.assign({}, request.body, {
          session_id: sessionId,
          conversation_id: conversationId,
          tool_refresh_revision: revision,
        });
        const payload = await this.fetchBind(request, controller.signal);
        const data = payload && (payload.data || payload);
        const result = data && data.tool_catalog_refresh;
        if (payload?.success === false || data?.session_id !== sessionId || data?.conversation_id !== conversationId ||
            !result || ![result.revision, result.added, result.updated, result.removed].every(
              (value) => Number.isSafeInteger(value) && value >= 0
            ) || result.revision < revision) {
          reply({ error: "宿主未确认当前会话的工具目录版本，请检查刷新协议配置。" });
          return;
        }
        reply({ revision: result.revision, added: result.added, updated: result.updated, removed: result.removed });
      } catch (error) {
        reply({ error: error?.status === 409
          ? "会话状态或工具目录版本已变化，请稍后重试。"
          : "宿主刷新工具目录失败，请稍后重试。" });
      } finally {
        clearTimeout(timer);
        this.state.refreshingTools = false;
      }
    }

    async bindToAetherCore() {
      if (this.state.binding || this.state.refreshingTools) return;
      const root = document.getElementById(this.config.rootId);
      const button = root.querySelector(".ac-embed-card");
      this.state.binding = true;
      button.textContent = this.config.labels.connecting;
      button.disabled = true;
      this.emitHook("onBindStart");

      try {
        const requestConfig = await this.buildBindRequest();
        const result = parseBindResult(await this.fetchBind(requestConfig));
        if (this.eventController.signal.aborted) return;
        this.setLastSessionId(result.sessionId);
        this.setLastConversationId(result.conversationId || null);
        this.state.embedUrl =
          result.workbenchUrl ||
          `${this.config.workbenchUrl}?embed_token=${encodeURIComponent(result.token)}&session_id=${encodeURIComponent(result.sessionId)}`;
        if (this.config.embedTheme) {
          this.state.embedUrl += `&embed_theme=${encodeURIComponent(this.config.embedTheme)}`;
        }
        if (this.config.embedThemeChangeable === false) {
          this.state.embedUrl += `&embed_theme_changeable=false`;
        }
        if (this.companion) {
          this.companion.ready = null;
          this.companion.integrated = false;
          this.companion.layout();
        }
        this.state.iframeLoaded = false;
        root.querySelector(".ac-embed-frame").classList.remove("is-loaded");
        root.querySelector(".ac-embed-frame").src = this.state.embedUrl;
        this.emitHook("onBindSuccess", result);
      } catch (error) {
        button.textContent = this.config.labels.retry;
        button.disabled = false;
        this.emitHook("onBindError", error);
        this.config.onError(error);
      } finally {
        this.state.binding = false;
      }
    }

    handleFrameLoad() {
      const root = document.getElementById(this.config.rootId);
      this.state.iframeLoaded = true;
      // A redirected or reloaded frame must confirm its own controls before we hide the fallback.
      if (this.companion?.integrated) {
        this.companion.integrated = false;
        this.companion.layout();
      }
      root.querySelector(".ac-embed-loading").style.display = "none";
      root.querySelector(".ac-embed-frame").classList.add("is-loaded");
      this._announceOrigin();
    }

    _announceOrigin() {
      this._notifyDrawerState(this.state.open);
      this._postToFrame({
        source: "aethercore-host",
        type: "aethercore:host-origin",
        payload: { origin: window.location.origin, refresh_tools: this.config.refreshTools === true },
      });
    }

    applyWidth(width) {
      this.width = width;
      const drawer = document.getElementById(this.config.rootId).querySelector(".ac-embed-drawer");
      drawer.style.width = `${width}px`;
      this.companion?.layout();
      this.emitHook("onResize", width);
    }

    startResize(event) {
      event.preventDefault();
      const root = document.getElementById(this.config.rootId);
      const drawer = root.querySelector(".ac-embed-drawer");
      const body = root.querySelector(".ac-embed-body");
      const shield = document.createElement("div");
      const startX = event.clientX;
      const startWidth = this.width;

      shield.className = "ac-embed-shield";
      body.appendChild(shield);
      drawer.classList.add("is-resizing");

      const handleMove = (moveEvent) => {
        this.applyWidth(this.clampWidth(startWidth + startX - moveEvent.clientX));
      };
      const handleUp = () => {
        window.removeEventListener("pointermove", handleMove);
        window.removeEventListener("pointerup", handleUp);
        drawer.classList.remove("is-resizing");
        this.companion?.saveWidth();
        shield.remove();
        this.cleanupResize = null;
      };

      if (this.cleanupResize) this.cleanupResize();
      window.addEventListener("pointermove", handleMove);
      window.addEventListener("pointerup", handleUp);
      this.cleanupResize = handleUp;
    }

    destroy() {
      if (this.cleanupResize) this.cleanupResize();
      if (this.proactiveTimer) window.clearTimeout(this.proactiveTimer);
      if (this.previewHideTimer) window.clearTimeout(this.previewHideTimer);
      if (this.previewStreamTimer) window.clearTimeout(this.previewStreamTimer);
      this.latestAssistantPreview = null;
      this.eventController.abort();
      document.getElementById(this.config.rootId)?.remove();
    }

    setSurface(surface) { this.companion?.setContext(surface); }
    compose(text, quote) { this.companion?.compose(text, quote); }
    presentResult(item) { this.companion?.present(item); }
    setBackgroundStatus(text) {
      if (!this.companion) return;
      this.companion.background = text;
      this.companion.refresh();
    }
    getPreference(key) { return this.companion?.prefs[key]; }

    setTheme(theme) {
      this.config.embedTheme = theme;
      this.companion?.refresh();
      this._postToFrame({
        source: "aethercore-host",
        type: "aethercore:theme",
        payload: { theme: theme },
      });
    }
  }

  window.AetherCoreEmbed = AetherCoreEmbed;
  window.mountAetherCore = function (options) {
    return new AetherCoreEmbed(options).init();
  };
})();
