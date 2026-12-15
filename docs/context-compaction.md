# 上下文压缩与故障恢复

## 调研

| Agent | 触发与目标 | 裁剪、摘要与保留 | 失败路径 |
|---|---|---|---|
| Codex CLI / OpenAI Responses | CLI 有 `/compact` 和 `model_auto_compact_token_limit`。Responses 另有服务端阈值和独立 compact 请求。 | Responses 由服务端返回可继续使用的压缩项。公开文档未给出具体裁剪对象、分块、输出额度或客户端无模型检查点算法。 | 独立 compact 的输入也必须能装入窗口。公开文档未承诺失败后继续任务。 [CLI 命令](https://learn.chatgpt.com/docs/developer-commands?surface=cli) · [配置](https://learn.chatgpt.com/docs/config-file/config-reference) · [Responses 压缩](https://developers.openai.com/api/docs/guides/compaction) |
| Gemini CLI | `/compress` 可强制运行。所查源码默认达到模型窗口 50% 开始压缩，并按大小切分，目标保留约 30% 最近历史。 | 先给工具结果设预算并把大结果写到临时文件，再总结旧段、保留近期上下文。摘要与近期历史重新估算。 | 上次摘要失败后，自动路径只尝试无模型截断。若无收益则返回原历史和状态，源文件没有承诺下一次模型请求一定成功。 [压缩实现](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/context/chatCompressionService.ts) |
| opencode Core v2 | 手动、自动或供应商溢出触发，按模型窗口预留摘要和输出空间。下述行为以 `dev` 分支 v2 为准。 | 可以用原生压缩或滚动摘要，保持完整归档、有限的近期原文。摘要输入逐级剪短工具输出、工具参数，必要时只留用户文本或省略旧交换。 | 摘要请求溢出后有限次降低目标，发布压缩结果。同一个模型步骤再次溢出可终止。源码里的确定性裁剪主要服务于摘要输入，v2 规范未承诺无模型摘要恢复。 [压缩实现](https://github.com/anomalyco/opencode/blob/dev/packages/core/src/session/compaction.ts) · [会话规范](https://github.com/anomalyco/opencode/blob/dev/specs/v2/session.md) |
| Aider | 历史 token 超过 `max_chat_history_tokens` 时总结历史，预算独立于主模型完整窗口。 | 尽量留最近约半个历史预算，旧段按摘要模型输入上限取样，摘要只收用户和助手正文。摘要和尾部仍过大时有限深度递归。 | 摘要逐个试配置的模型，全部失败时该函数抛错。该函数没有无模型压缩回退，所引源码没有规定最终 UI 文案。 [历史实现](https://github.com/Aider-AI/aider/blob/main/aider/history.py) · [配置](https://github.com/Aider-AI/aider/blob/main/aider/website/docs/config/aider_conf.md) |

旧 AetherCore 给旧历史反复分块并递归合并。每块都依赖模型给出完整正文，任何一次失败都可能废掉整轮结果。现网报告的三次重试使用相同的 4096 输出额度，均被思考占满。旧流程又在模型摘要之后无限量拼回精确事实，并且压缩候选只需低于硬上限。手动命令未接住模型截断异常。

## 预算和状态

默认由运行时管理上下文。前端仍可展示 context_status，用户仍可用 /context 和 /compact。默认不向模型发送预算提醒，也不提供查询余额和主动压缩工具。设置 CONTEXT_AGENT_BUDGET_ENABLED=true 可恢复旧行为。事件计数本身不能证明模型收到了提醒。

请求按当前部署编译，计入工具、系统、历史和本轮附加消息。净输入上限等于模型窗口扣除本轮输出预留和安全余量。冷启动沿用软阈值和目标上限配置。积累四次正增长后，取最近最多十六次正增长的高分位，最多为下一步预留净窗口的四分之一。缓存命中的输入仍参与计量。切换模型重置增长样本。目标只限制上界，实际大小由内容决定。系统规则和最新真实输入不能同时容纳时明确报错。

|路径|处理方式|适用条件|
|---|---|---|
|轻裁剪|将旧的大型工具结果替换为可回查的回执，保留工具配对和协议要求的推理。判重同时比较工具、参数和结果。|兼容协议自动触发，重新编译达标即可结束。手动压缩走语义交接。|
|文本交接|从本次裁剪前的可见历史按顺序提供用户、回答、上次交接和工具调用及结果。排除临时预算、推理和展示副本。按编译后预算优先在工具组边界分块，超长单条续段标明来源和偏移，要求模型归纳目标、约束与事实、已完成与证据、待办与疑问。|分块与重试共享部署 compaction_max_calls，默认 3。单次交接流程超时由 CONTEXT_COMPACTION_TIMEOUT_SECONDS 控制，默认 120 秒。缺块、格式不符或超时不能当作成功摘要。|
|恢复原文|checkpoint.py 保留系统规则和最新真实用户输入。优先选入首条用户输入、从新到旧的其余用户输入、加载的 Skill 和最近一条可独立重放的助手回答。整条取舍，按时间顺序呈现。兼容协议在预算允许时额外保留当前工具循环最后一组完整调用及回执。|不匹配“继续”等关键词。历史用户输入合计过长时无法保证全部同时驻留。模型对更正和有效范围的判断只写入交接，不改写原始消息。|
|归档降级|缺失语义交接时使用带来源的恢复提示。若仍过大则按依赖组缩窗，保留归档边界。|软触发时若摘要失败、原窗口仍可用，优先保留原窗口并冷却。显式关闭、强制压缩失败或结果过大时允许归档降级。无收益不提交。|
|原生检查点|显式启用的部署保留原生协议和当前任务尾部。端点不可用或候选过大时回到文本流程。|签名和不透明内容由供应商处理，客户端不能保证其内部保留粒度。|

压缩提交前检查消息、账本版本、归属、权限和工具变更。新检查点和裁剪回执通过消息 ID 与 SHA-256 版本回读历史。旧记录无版本时沿用原兼容逻辑。原文包括账本实际收到的内容，无法恢复上游已截掉或过期的外部结果。切换模型协议时重新投影，用户和 Skill 正文不走旧证据的字节摘录。检索仍限现有会话能力。

## 代码与可观测性

- `context_pipeline.py` 中的 `compact_session_async` 统一预算、选择候选并拒绝过期写入。`_prune_history` 和 `_handoff` 负责本地路径。`_compact_to_fit` 负责极端兜底和归档边界。成功事件记录策略、节省量、影响条数、降级代码和耗时。
- `summarizer.py` 中的 `CompactionSummarizer.summarize` 编译摘要请求并限制次数。截断异常携带供应商 usage，下一次请求据此上调输入校准。每次模型调用的 prompt、completion、reasoning usage 和 finish reason 仍记录在 `context_attempts`。
- `engine.py` 中的 `_stream_user_compaction` 报告裁剪、摘要、结束阶段。模型失败降级到本地候选。没有可提交候选时手动命令返回具体提示，用户可继续对话。取消沿原 run 取消路径传播。
- `history_store.py` 保留同一 message ID 的原始版本，并避免把已经主动裁剪的推理恢复到模型窗口。模型窗口、审计转录与原文恢复仍走原有 v4 账本。

## 灰度和回退

先灰度少量宿主，使用脱敏的长会话验证手动、软阈值、供应商溢出和断线重连。默认 `CONTEXT_COMPACTION_MODEL_ENABLED=true`。设为 `false` 后重启可切换到纯本地压缩，便于独立验证裁剪效果和停用出问题的模型。无需迁移历史数据。回滚应用版本前保留原账本，使用同样的旧会话回读检查确认归档连续。

在日志中按策略和错误码聚合压缩次数、降级比例、耗时和节省比例。从 `context_attempts` 对照摘要失败时的输出额度与 reasoning usage。验收应包含同一会话压缩后紧接着发一条消息、全文按 ID 回读、重复压缩不重复创建检查点。需要单独统计仍被供应商拒绝的请求和真正不可裁剪的输入。
