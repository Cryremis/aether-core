# AetherCore

The [context reliability audit](docs/context-runtime-audit.md) maps each design requirement to production code and regression coverage, including DeepSeek reasoning replay, native protocol state, bounded compaction, cancellation and event recovery. The settings panel provides an offline contract check; per-session context diagnostics expose metadata without prompt or reasoning content. Real model quality remains a deployment acceptance check.

Context warnings now include estimated usage and remaining token budgets. Agents can query `get_context_remaining` and request compaction through the authorized tool flow; native protocol notices preserve append-only history. See [budget behavior and compaction modes](docs/context-runtime-operations.md#模型可见预算和主动压缩).

Missing DeepSeek text reasoning no longer stops valid tool execution: existing reasoning is replayed unchanged and absent reasoning is sent as an empty required field. Recoverable model faults retry with defaults AGENT_MODEL_RETRY_ATTEMPTS=6 and AGENT_MODEL_RETRY_WINDOW_SECONDS=120; developer diagnostics stay in service logs. These settings can be reduced to 3 and 60 for rollback.

Capability scopes, MCP configuration, and the extension store are documented in [docs/capabilities.md](docs/capabilities.md).

See [context runtime operations](docs/context-runtime-operations.md) for model configuration, v3 storage migration, recovery, rollback and an offline-network vLLM probe. This release retains reasoning and native protocol state, creates real checkpoints with retrievable source history, and leaves unspecified sampling parameters to the model. Explicit settings remain effective. Platform and personal settings support Chat Completions, Responses and Messages; set the actual deployment context limit. `AGENT_MAX_CONTINUATIONS=2` bounds automatic continuation. Storage upgrades require a coordinated database and session-directory backup for rollback. Default ports and sandbox settings are unchanged.

[🌐 Live Demo](https://cryremis.github.io/aether-core) | [中文说明](./README.zh-CN.md)

> Agent infrastructure for multi-product integration scenarios, so teams do not have to rebuild an Agent Runtime from scratch for every product.

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-0f172a.svg)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-2563eb.svg)](./backend/pyproject.toml)
[![React 19](https://img.shields.io/badge/react-19-0ea5e9.svg)](./frontend/package.json)
[![Docker sandbox](https://img.shields.io/badge/runtime-docker_sandbox-16a34a.svg)](./docker/sandbox/Dockerfile)

AetherCore is an Agent-as-a-Service platform that packages a shared Agent Runtime, an embedded Workbench, sandboxed execution, a host integration layer, files and skills, and long-context orchestration into one deployable foundation. Through an SDK-style integration path, teams can quickly embed a ready-made workbench into their own products.

The goal of the project is to let multiple products reuse the same Agent capability layer, instead of rebuilding chat orchestration, tool execution, session storage, sandbox security, and embedded interaction flows over and over again.

Whether you only want a chat surface or need a full AI Agent workbench, AetherCore can cover both.

![preview](./site/assets/social-preview.gif)

## What AetherCore Provides

- Admin login and standalone workbench access
- Embedded workbench flows based on platform registration, bootstrap, and bind
- Dynamically injected tools, files, skills, and other host-side capabilities for the Agent to use
- User-level and platform-level LLM override configuration
- Platform baselines for files, skills, and workspace content
- Platform runtime image management and audit views
- Persistent scheduled Agent tasks with approval, execution history, and lease recovery

## Agent Capabilities

- Streaming long-context conversations
- Asking follow-up questions proactively and presenting options to users
- [Image attachments, vision and image generation, media previews, and file downloads](docs/chat-media.md)
- Planning lists
- Skill upload and usage
- Sandboxed command execution
- Web search and retrieval
- Automatic long-context compaction
- Session branching, message editing, and rerunning conversations
- Creating and managing scheduled tasks through built-in tools

## Product Preview

### Full Workbench

![Workbench](./site/assets/workbench-preview.png)

### Embedded Workbench Inside a Host Product

![Embedded workbench](./site/assets/embed-preview.png)

### Long-running Task Execution

![AetherCore demo](./site/assets/demo-preview.gif)

### Platform Governance and Runtime Control

![Admin console](./site/assets/admin-preview.png)

## Good Fit For

- Teams that want to embed an Agent panel into an existing SaaS product or internal system
- Teams that need the Agent to actually use tools, files, and command execution instead of only chatting
- Teams that want multiple products to share one Runtime
- Teams that need centralized model policy, platform baselines, and audit
- Teams that care about sandbox isolation and execution boundaries early

## Where It Sits In The System

```mermaid
flowchart LR
    A["Host Product"] --> B["AetherCore Bind Flow"]
    B --> C["Session + Platform Context"]
    C --> D["Agent Runtime"]
    D --> E["LLM"]
    D --> F["Sandbox Tools"]
    D --> G["Host Tools"]
    D --> H["Files / Skills / Artifacts"]
    C --> I["Workbench UI"]
    A --> I
```

## Typical Use Cases

- Embed an Agent workbench into an existing SaaS or internal system.
- Standardize Agent infrastructure for multiple products on one Runtime.
- Run tool-using Agents while isolating command execution in a sandbox.
- Support compound workflows that combine chat, files, skills, and generated artifacts.
- Inject different default workspace content and configuration for different platforms.

## Scheduled Agent Tasks

AetherCore supports durable scheduled tasks with interval, daily, workday, weekly, and standard 5-field cron frequencies. A task can run in a fixed session or create a fresh session for each occurrence. Tasks are stored in SQLite, each trigger is materialized exactly once in a transaction, and workers use leases to recover after process restarts.

The Workbench sidebar includes a Schedules view for creating, pausing, resuming, editing, manually running, archiving, and restoring tasks. You can open it directly at `/workbench?sidebar=schedules`. Agents can also use `schedule_create`, `schedule_list`, `schedule_update`, `schedule_pause`, `schedule_resume`, `schedule_restore`, and `schedule_delete`. Agent-created tasks start immediately until the unified approval system is introduced.

The API is available under `/api/v1/agent/schedules`. The scheduler is enabled by default and can be disabled with `SCHEDULER_ENABLED=false`; task management APIs and history remain available, but no new background trigger is dispatched. Other defaults are `SCHEDULER_TICK_SECONDS=5`, `SCHEDULER_WORKERS=4`, `SCHEDULER_LEASE_SECONDS=120`, `SCHEDULE_MAX_PER_OWNER=50`, and `SCHEDULE_MIN_INTERVAL_SECONDS=60`.

## Quick Start

### Prerequisites

- Python `3.11+`
- Node.js `20+`
- Docker

### 1. Configure the backend

Create `backend/.env` from `backend/.env.example`, and set at least:

- `LLM_BASE_URL`
- `LLM_MODEL`
- `LLM_API_KEY`
- `AUTH_SECRET_KEY`

If you want to prepare configuration in a more production-oriented way, start from `backend/.env.production.example`.

### 2. Install dependencies

```bash
cd backend
pip install -e .[dev]
```

```bash
cd frontend
npm install
```

### 3. Build the sandbox image

```bash
docker build -t aethercore-sandbox:latest -f docker/sandbox/Dockerfile .
```

### 4. Start the development environment

```bash
python run_dev.py start
```

Useful commands:

```bash
python run_dev.py status
python run_dev.py restart
python run_dev.py build frontend
```

### 5. Start the production environment

```bash
python run.py status
python run.py start
python run.py health
```

Default local ports:

- backend: `127.0.0.1:8100`
- frontend: `127.0.0.1:5178`

## How To Embed It Into Your Product

AetherCore can be embedded into an existing product as a workbench while still reusing the same backend Agent Runtime. A host product can bind the current user and page context into an AetherCore session, and can also expose host APIs as tools for the Agent to call when it needs product data or host-side actions.

Recommended integration flow:

1. Register a platform in AetherCore.
2. Keep `host_secret` only on your backend.
3. Provide a host-side bind endpoint, such as `/api/v1/aethercore/embed/bind`.
4. Return `token` and `session_id` to the browser.
5. Mount the embedded workbench through the universal adapter.
6. If the Agent needs to call your product APIs, add host tools as needed.

The admin console generates a dedicated integration guide for every registered platform. That is the main place to copy integration code, because it knows the current platform key, host secret, same-origin or cross-origin deployment mode, authentication mode, and backend framework template.

If you only need an embedded workbench, keep host capabilities empty. If you want the Agent to use product data, add host tools during bind so AetherCore can call controlled product APIs on behalf of the current user.

Relevant entry points:

- [host-adapters/universal/aethercore-embed.js](./host-adapters/universal/aethercore-embed.js)
- [host-adapters/universal/README.md](./host-adapters/universal/README.md)
- [docs/host-integration.md](./docs/host-integration.md)
- [docs/host-integration-standard.md](./docs/host-integration-standard.md)

## Repository Layout

```text
AetherCore/
  backend/          FastAPI runtime and APIs
  frontend/         React workbench
  host-adapters/    Host integration adapters and assets
  docs/             Architecture and integration docs
  docker/           Sandbox image definitions
  ops/              Runtime and deployment notes
  site/             Static GitHub Pages project site
```

## License

Apache-2.0. See [LICENSE](./LICENSE).
