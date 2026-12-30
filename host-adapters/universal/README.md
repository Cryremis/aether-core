# Universal Embed Adapter

This directory contains the browser-side adapter used to mount AetherCore inside a host product.

Most host platform owners should not use this file as their integration guide. After registering a platform in the AetherCore admin console, open the platform's built-in integration guide. That page generates copyable frontend and backend snippets with the correct `platform_key`, `host_secret`, deployment mode, and framework examples.

## Files

- `aethercore-embed.js`: the framework-agnostic browser loader served from `/api/v1/host/public/embed/aethercore-embed.js`.

## Assistant Preview

The universal adapter can show the latest user-visible assistant text beside the launcher. Reasoning, tool calls, and tool results are excluded at the Workbench event source. The preview replaces the previous text, is clamped to three lines, and opens the Workbench when clicked. Text received while the Workbench is open is retained and the latest unseen preview is shown when the drawer closes.

The capability is opt-in for existing hosts:

```js
window.mountAetherCore({
  // Existing bind options...
  assistantPreview: {
    enabled: true,
    proactive: {
      enabled: true,
      messages: [
        "快来试试，我可以帮你操作平台。",
        "有什么问题可以来问我。",
      ],
    },
  },
});
```

Proactive prompts first appear 30-60 seconds after the page opens. After a prompt is actually shown, the next eligible prompt time is randomized between one and four hours and persisted per platform user. A prompt appears at most once per browser-tab session. An open Workbench or active `input`, `textarea`, or `contenteditable` field defers the prompt instead of consuming it. These defaults can be overridden through `assistantPreview.proactive`.

Live assistant previews are independent from proactive prompt suppression. Public instance methods `showAssistantPreview(text)`, `hideAssistantPreview()`, and `destroy()` are available for host lifecycle integrations. `onAssistantPreview` observes normalized preview updates.

Preview metadata optionally includes `runId`, `attemptId`, `seq`, and `contextEpoch`, alongside the existing message/content identifiers. Status is `streaming`, `completed`, or `incomplete`; a truncated response is terminal for preview throttling but is not a completed answer. The adapter ignores duplicate or older sequence numbers within the same session/run. Gaps are permitted because reasoning and tool events are not assistant previews. Older hosts that omit this metadata retain their existing behavior.

## Host Lifecycle Events

The Workbench notifies the adapter when an agent run or tool call changes state. Host products can use `onRunStatus` to activate their own page-command channel, and `onToolStatus` for a more precise wake-up signal. The events carry lifecycle metadata only; host page commands remain owned by each host product.

```js
window.mountAetherCore({
  onRunStatus(payload) {
    // payload.active is true while the run is active.
  },
  onToolStatus(payload) {
    // payload.status is "started" or "finished".
  },
});
```

## Companion and side-by-side mode

Use the current adapter and embedded workbench together. To enable the companion, add these options to the existing mount call.

```js
const assistant = window.mountAetherCore({
  ...existingOptions,
  getUserId: () => currentUser.id,
  assistantPreview: { enabled: true },
  companion: {
    dockTarget: "#root",
    layout: "dock",
    minContentWidth: 760,
    // lockLayout: true,
    // selectionRoot: "main",
  },
});

assistant.setSurface({
  title: "Documents",
  actions: [{ id: "explain", label: "Explain", prompt: "Explain this document." }],
});
```

- Choose a resizable app container outside the embed root. On wide screens the adapter reserves space by setting its inline width. Closing or destroying restores the original width. Missing targets and small viewports fall back to an overlay. Set `layout` to `"drawer"` to prefer an overlay. Set `lockLayout` to enforce the host preference where space permits.
- Call `setSurface` after navigation. For asynchronous suggestions, pass a plain-text `message` while loading, then update `actions` with reviewed text prompts. Optional `heading`, `refresh` and `refreshLabel` customize the list and retry control. Hosts own the recommendation source, cancellation and freshness. Never bind model output as an executable callback. Up to three shortcuts can prefill text or supply a host-controlled `invoke` callback. `compose(text, { label, text })` prepares a message with an optional removable quote. Sending uses the bound workbench session and requires a matching frame, origin and session. An unconfirmed send keeps the input for review.
- Selection is local to the host document. Mark sensitive regions with `data-ac-private`, restrict the eligible container with `selectionRoot` or disable via `selection: false`. The user chooses a selection and sends it explicitly. Form controls and editable content are excluded.
- Use `presentResult({ id, title, text, evidence, quiet: true, actions })` for asynchronous results. Use stable IDs and plain text. Only the host should define callbacks. Quiet results do not open the panel. Supply `setBackgroundStatus(text)` for progress and clear it with an empty string.
- Additional `companion.preferences` entries accept `{ key, label, initial, choices: [{ value, label }] }`. Read with `getPreference(key)` and listen via `companion.onPreference(key, value)`. Layout, width and preferences use browser storage scoped to platform and user. Destroy on logout before mounting for another account. Omit `companion` to retain the original launcher.

### Server-side snapshot analysis

An authenticated host backend can POST JSON `{ "instruction": "Summarize the failure", "evidence": "..." }` to `/api/v1/host/analyze` with the existing `X-Aether-Platform-Secret` header. Keep this credential on the server. Authorize the reader, redact sensitive input, deduplicate requests and set retry policy in the host. The endpoint uses the platform's model configuration with a 60-second model timeout. It creates no conversation or workspace and supplies no agent tools. Limits are 2,000 instruction characters and 16,000 evidence characters. Read plain text from `data.content`. Treat the result as untrusted and require explicit confirmation for changes.

## Maintainer Notes

- Keep this adapter framework-neutral. Host products should configure it through `window.mountAetherCore(...)`, not by editing the adapter.
- Keep generated examples in `backend/app/services/platform_integration_service.py` aligned with any adapter API changes.
- Host tool examples and bind details belong in the built-in integration guide, because that is the surface platform owners use while onboarding.
