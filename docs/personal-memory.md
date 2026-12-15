# 个人记忆与历史查找

用户在 **个人设置 → 记忆与历史** 中查看、搜索、新增、修改、停用和删除个人记忆。默认启用读取、自动学习、跨会话查找。三个开关相互独立。列表每页 12 条，点击单行摘要展开全文。记忆筛选词通过请求头发送，接口禁止缓存。工作台已绑定会话后可以把当前会话切换为临时会话。

|设置|生效范围|
|---|---|
|使用个人记忆|控制后续请求的偏好注入及 memory 类型检索。仅启用的记录参与。关闭不会删除记录。|
|自动学习|模型使用 suggest_memory 保存长期偏好摘要，立即生效。关闭后仍可手动添加或明确要求记住。旧待确认记录迁移为停用。|
|个人指令|最多 16384 字符的用户级 Markdown，在普通会话中独立加载。个人指令保持用户权限，当前请求优先。|
|跨会话查找|关闭后 search_history 仅查当前范围，chat_list 和 chat_read 也不能读取其他会话。独立的跨会话发送仍按原流程审批。|
|临时会话|当前会话不读取或贡献个人记忆，也不作为其他会话的检索来源。原始会话仍按平台策略保存。从临时会话创建的分支继承临时模式。关闭临时模式后该会话重新可见。|

已发送的答复、历史工具回执和用户复制的文件不会随删除记忆而消失。删除记录会写入内容指纹，避免相同内容被自动加入。删除或手动改写有来源的记忆后，其他会话的历史查找会跳过那条来源消息。原会话自身仍可查阅，其他消息中的转述不受影响。需要重新保存可手动添加。明确记住支持单条简短指令；复杂内容建议通过设置录入。自动总结不校验原话，可能误判，用户可编辑或删除。编辑和重跑会撤销被改写或截去的原话所产生的记忆，用户在设置中另行改写的记录独立保留。每条最多 4096 字符，注入按最近修改优先，整条选入，总正文预算 8192 字符。凭据检测只能减少误存，不能代替数据脱敏。

## 工具调用

1. search_history 传入 query 和可选 scope、kinds、since、until、limit、cursor。scope 支持 auto、current、personal、project。项目标识来自会话 metadata 的 project_id，缺失时使用工作区。正文匹配会折叠大小写和空格，也支持空格分隔的多个条件。先核对 coverage，存在 next_cursor 时按相同参数续查。
2. read_history 使用搜索返回的 ref。exact 读取正文，around 取前后各两项，thread 沿有效历史分段读取，manifest 列出对应目录。可用 offset 和 limit 指定字符区间。公开 JSON 回执支持 path 指定 JSON Pointer。分页时保持 ref、view、path 不变，传 next_cursor。要求完整阅读时检查 complete 和 issues。
3. copy_workspace_file 使用其他会话的文件 ref 和 destination 文件名，在当前 work 根下独占创建新文件。禁止覆盖、路径穿越、软链接和普通工作区硬链接。源发生变化需重新搜索。只复制用户要求的内容。
4. suggest_memory(content) 将模型总结直接保存，返回 saved 或 unchanged。停用自动学习时拒绝。仅记录来源指针供编辑和删除时失效，不复制用户原句。
5. manage_memory(action) 支持 list(query,page)、add(content)、edit(id,content 或 state)、delete(id)、settings、configure(instructions,use_memory,auto_learn,search_history,temporary)。修改前由模型取得用户同意，不新增确认流程。临时模式仅允许单独设置 temporary=false。instructions 整体替换，传空串清空。管理范围限本人的记忆、指令和本页开关。

调用参数及接口结果保留 JSON。模型看到的检索结果每行一个短引用、来源和命中片段，next 表示后续游标，partial 表示范围缺失。旧版 quote 参数已替换为 content。升级时请同步更新客户端工具定义。

## 隔离和运行限制

- 复用现有会话归属与平台、组织、外部身份字段，不根据账号名称合并。已删除、归档、隐藏和临时来源不参与跨会话检索。WeLink 的明确私聊可发起查询。群聊和缺少可信私聊标识的 WeLink 会话禁用私人能力。
- 搜索展开当前可达的压缩检查点，跳过内部指令、模型推理、搜索工具输出和销毁的子助手。不从旧分支恢复已重写的消息。引用按发起会话、主体、开关代次、来源和版本验证，有效期一小时。来源正文变更返回 SOURCE_CHANGED。
- search_history、read_history 和 chat_list、chat_read 的读取结果仅投影到下一次模型响应。工具角色保留，原文不写回新会话的模型消息或可重放回执。下一次请求会再次检查当前身份和设置代次。压缩、重启或需要再次核实时应重新搜索。此策略不会撤回已发送的事件、已保存的答复或副本。
- 消息和回执按会话批量读取。未开启存储加密时，进程内按数据库、用户和会话缓存可见文本，按估算大小限制为 32 MiB，最长 60 秒。权限单独校验，快照、回执版本和已销毁子助手集合变化都会使缓存失效。加密实例跳过缓存。精读已知文件会重新检查路径、权限和内容摘要，无需重扫目录。
- 按需查账本和文件系统，没有独立的全文或向量索引。每个搜索批次最多访问 16 个其他会话。文件正文支持 UTF-8，单文件最多 8 MiB，单批累计约 32 MiB，每个根目录最多扫描 2000 项。超限、缺失等情况通过 partial 或 issues 报告。只支持工作区所有者路径下的 work、授权的技能根目录和市场安装包当前版本。没有历史文件快照，不执行脚本。
- 服务初始化自动创建 personal_instructions、personal_preferences、personal_memories、forgotten_memories、forgotten_memory_sources、private_sessions、history_handles 和 history_receipt_versions。记忆正文和不透明句柄内容沿用账本加密配置。回滚旧版服务不会删除新增表。
- 在 backend 目录执行 python -m pytest tests/test_personal_history.py tests/test_cross_chat.py。相关测试使用临时 SQLite、真实工具分发及隔离文件系统。
