# Agent Harness 并发、推理诊断与评测

调度器以 SQLite 队列为准。`GET /api/v1/agent/schedules/health` 返回待执行数 `queued` 和最早入队任务的等待秒数 `oldest_queued_age_s`。默认租约 120 秒，每 30 秒续期。调度器在运行期间回收过期租约并取消关联的 Agent run。终态写入同时检查执行 ID、租约所有者、状态和有效期。

运行限制按服务进程配置。当前 SQLite 部署使用单个 API 运行进程承载同一份状态目录，进程内可运行多个调度 worker。达到 Agent 并发上限时，新消息返回 `429` 和 `Retry-After`。同会话已有活跃运行时仍返回 `409`。供应商并发按模型服务的目标地址共享，等待超过上限后进入现有模型重试策略。

| 环境变量 | 默认值 | 用途 |
| --- | ---: | --- |
| `MAX_CONCURRENT_AGENT_RUNS` | `128` | 一个进程中同时准入和执行的 Agent run 数 |
| `MAX_CONCURRENT_LLM_REQUESTS_PER_PROVIDER` | `32` | 一个模型服务地址内的调用并发数 |
| `LLM_QUEUE_TIMEOUT_SECONDS` | `10` | 等待供应商并发额度的秒数 |
| `SCHEDULER_LEASE_SECONDS` | `120` | 调度租约时长，续租周期取租约的三分之一与 30 秒中的较小值 |
| `CACHE_FRIENDLY_PROMPT_MODE` | `false` | 新会话的默认提示词模式，会话级设置可覆盖 |

## 遥测与 A/B

个人设置中的「开发者观测与推理诊断模式」默认关闭。开启后，助手消息下方可展开推理指标，工作台右上角可打开会话抽屉。抽屉的 A/B 选择保存在会话中，对下一次运行生效。A 沿用默认组装逻辑。B 从首次使用时冻结系统前缀和工具 schema，在请求末尾附加当轮状态。工具实际执行继续校验授权和可用性。预算触发的结构化压缩可能推进历史边界，`context_compacted` 事件包含 `compaction_triggered` 标记。

`GET /api/v1/agent/{session_id}/inference/telemetry` 提供按 `before` 游标分页的请求级数据。传入 `include_summary=true` 可同时取得整个会话的 A/B 汇总。`PUT /api/v1/agent/{session_id}/inference/mode` 接受 `{"cache_friendly_prompt_mode": true}`，传 `null` 恢复使用服务默认值。SSE 的 `inference_telemetry` 事件包含模型请求指标，`tool_finished` 带当前请求累计工具耗时。`trace_id` 与 run ID 对应。

TTFT 从 HTTP 请求发送计时，分别记录首个思考、正文或工具调用片段。TPOT 按服务端观测到的输出耗时和供应商报告的输出令牌计算，无令牌用量时使用输出片段数。观测耗时包含消费流式数据时的背压。无流式首包观测时，TTFT 留空。缓存命中率使用缓存令牌除以输入令牌，输入为零时记零。前缀审计使用最终模型请求的哈希，区分系统提示、工具目录、历史编辑或压缩、末尾状态更新和纯追加。

## SQLite 迁移与回退

服务启动时为旧 `context_attempts` 幂等添加 `telemetry` JSON 列，并创建 `context_prefix_checkpoints`。旧行保留，历史请求的新增指标留空。前缀表每个会话每个实验模式只保留最新指纹快照，无需存量回填。会话文件新增可选的模式和静态快照字段，旧文件继续按默认值加载。回退应用版本时可保留新增字段和表。关闭实验可将会话选择切回 A，或清除会话覆盖并使用默认值。

## 本地验证与报告

在 `backend` 目录运行以下命令。每次评测使用独立的临时 SQLite 与工作区。测试用例里的工具调用全部由 fixture 接管，未匹配或参数非法的调用会被记录并导致用例失败。`--mock-llm` 使用确定的 SSE 响应，能验证 Harness 和断言，适合持续集成。

```powershell
python -m eval.runner --mock-llm --eval-dry-run --repeats 3 --output ../.runtime/eval/golden
python -m eval.eval_ab_compare --mock-llm --eval-dry-run --repeats 3 --output ../.runtime/eval/ab
python -m eval.load_test --mock-llm --concurrency 50 --sessions 50 --turns 4 --output ../.runtime/eval/load-50
```

将 `--cases` 指向自己的用例文件，参考 `backend/eval/eval_cases.schema.json` 和三个脱敏例子。`mock_steps` 只在模拟模型时生效。用测试推理机运行时去掉 `--mock-llm`，设置 `EVAL_LLM_BASE_URL` 和 `EVAL_LLM_MODEL`，需要认证时另设 `EVAL_LLM_API_KEY`。报告输出为 JSON 和 Markdown，包含 Pass@1、Pass^k、平均步数、缓存命中率和 TTFT 分位数。压测还报告会话 P50/P95/P99、事件循环延迟、SQLite busy、进程内存变化和失败计数。`--trace-python-heap` 可额外采集 Python 分配数据，会增加压测开销。A/B 的模拟模型不会报告缓存命中，真实缓存收益和服务容量以测试推理机实测为准。
