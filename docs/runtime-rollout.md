# 运行平台落地计划与操作手册

业务口径为平日几千日活、突发几千个活跃 Run，数万并发作为挑战目标。一次 Run 是一个会话内的一次执行，子代理独立计数。排队、等待用户输入、SSE 在线数、同时推理和同时执行命令各自计量。本文对照[改造前基线](agent-runtime-scaling.md)，给出当前可用实现、验证范围和仍需完成的放行条件。

**发布结论**　保留单机默认值，集群使用 [Compose 灰度发布手册](../ops/cluster/README.md)。本机模拟结果尚不足以直接放行千路真实流量。当前目标上限为 1000，3000 以上的测试延后。每个阶段都要同时看数据正确性、尾延迟、资源上限和故障恢复。

灰度限制启用后的本机高频复测使用 5 个 Worker、10 个租户、每秒 35 个请求和每个响应 380 个正文帧。峰值 1000 个 Run 持续 27.23 秒。1000 个终态和订阅均完成，391000 条事件全部持久化。准入 P95 为 41.41 ms，到达至确认为 59.73 ms，创建到启动为 0.18 s，99.7621% 的事件在 250 ms 内提交。该结果来自模拟模型、服务层订阅和临时 PostgreSQL。另用持久卷及独立模拟 HTTP 模型完成了小流量 Nginx、登录、SSE、故障告警和异库恢复演练，尚未实测生产多机和持续千路 HTTP 流量。

最终组合使用每进程 6 个业务连接、8 个 API 准入槽、每批最多 32 个快照准入和 128 个事件。1000 路高频、5000 路低频和 1000 个请求集中提交三次短测全部完成且脚本返回 0。集中提交同配置两次服务端准入 P95 分别为 209.58 ms 与 191.41 ms，含发生器等待的 P95 仍超过 2 秒。不能据此承诺突发 SLA。记录详见第 6 节。

加入最近终态索引和 Worker 容量上报后，同配置再次通过。峰值持续 28.90 秒，准入 P95 为 25.10 ms，到达至确认 P95 为 36.94 ms，创建到启动 P95 为 0.14 s，99.71% 事件在 250 ms 内提交。391000 条事件、1000 个订阅终态和 1000 笔模拟结算核对一致，事件死锁为零。复测命令在 backend 目录运行。

```bash
python -m eval.docker_cluster --runs 1000 --nodes 5 --tenants 10 --rate 35 --frames 380 --delay .1 --subscribe --min-peak-seconds 10 --check-latency --batch-size 128 --db-pool-size 6 --output ../.runtime/eval/pg-linux-1k-canary-final.json
```

## 1. 实施顺序

| 阶段 | 已落地的修改与入口 | 下一道验收门槛 |
| --- | --- | --- |
| P0 单机 | 启动前 SQLite 文件独占，delta 跨 Run 合并提交，触发提交的协程等待确认。SSE 按 256 条分页。会话缓存按最近使用、序列化字节估算和 TTL 限制强引用，仍被请求持有的对象保持身份。独立清理过期事件，等待用户查询按末尾事件定位。工作区按到期条件分页轮转 | 在同等机器和真实长上下文重跑基线，确认取消时不丢帧，持续运行跨过 24 h 的保留期，验证磁盘、缓存和清理速率 |
| P1 一致性 | 版本化 PostgreSQL schema、离线导入、持久化准入、条件领取、心跳、过期回收、工具回执、跨进程取消及 SSE 重连。独立调度器承载原定时与跨会话流程 | 预生产演练真实进程退出、主库切换、网络分区、重复回答、工具调用未知结果和旧版本回退。逐个检查宿主、工作台、管理员、记忆与技能路径的 PostgreSQL 兼容性 |
| P2 执行与资源 | 多 Worker、工作区节点绑定、节点命令上限、全局模型并发与 RPM/TPM 预算、可选 S3 归档。提供隔离突发测试 | 1,000 → 3,000 → 5,000 分档验证。真实模型、真实工具、真实文件、慢 SSE 和节点故障均满足第 6 节，目标档运行 48 h |
| P3 挑战目标 | 预留通过存储、执行和订阅边界单独扩容的路径 | 先取得千级稳态曲线。10,000 和 30,000 分别规划事件分区、通知扇出、租户公平调度和按工作区分片，测出单一瓶颈再引入独立消息系统 |

## 2. 数据所有权与失效处理

- [运行准入](../backend/app/services/agent_run_service.py)复用现有 HTTP、SSE、工作台和宿主鉴权。集群先把 Run 与 dispatch 占位同时落库，唯一索引限制同会话并行。主流程把已确认的会话修订与队列就绪在同一事务发布。回调和跨会话投递有各自的持久化边界。应答复用原 run_id，补充事件后再允许领取。占位超时由调度器终结。宿主可收到 queued。过载保留 429 和 Retry-After，同会话冲突返回 409。
- [执行队列](../backend/app/cluster/dispatch.py)按租户累计虚拟完成时间加上候选任务排名除以权重排序。子任务在租户内优先，同类按入队时间排序。空闲租户回归时从当前调度时钟起步。每次批量领取使用短事务锁和 SKIP LOCKED，节点绑定、租户执行上限和租约代次在同一事务内生效。工作区受节点亲和性限制，权重按领取次数计算，无法保证同等模型时长或 token 份额。Worker 保留子任务槽。租户执行槽已满时拒绝新子任务，以免父任务无限等待。
- [接管边界](../backend/app/cluster/recovery.py)包括租期内未开始执行就失联的任务和首轮模型请求发出前保存了检查点、尚未提交任何后续事件的任务。后者要求账本修订、事件游标和模型配置匹配，attempt 尚无输出，未取消、未超时、无工具记录及子任务。失效尝试标为 invalid，保留原 Run、用户消息、轮次及起始时间，仅重新生成模型响应。模型端可能已接受旧请求，旧预算保守保留，无法保证只计费一次。跨过这些边界后明确中断，禁止自动重发工具。
- [事件交付](../backend/app/cluster/streams.py)由 API 按活跃 Run 批量读取 PostgreSQL。每批最多 128 个 Run、每个最多 64 条增量。客户端按 seq 去重。堵塞时主动断开，使用 after_seq 续传。已过期游标返回 410 或 replay_expired。工作台可从已提交事件复原活动视图。现阶段仍需测量大消息的字节上限与集中重连压力。
- [模型额度](../backend/app/cluster/quota.py)在按进程限制之外，再按模型地址共享全局并发、滚动 60 秒请求数与 token 预算。预留输入估算和输出上限，用实际用量结算。无可信用量时保留预留。多个地址若共享同一厂商账号，需要在上游网关统一配额。租户日预算按请求预留时刻的 UTC 自然日累计，在全部模型地址间共享，结算幂等。实际用量大于估算会超出预算并限制后续请求。租约外的模型请求只受上游预算限制。
- [工作区](../backend/app/services/workspace_runtime_service.py)按 workspace_id 绑定稳定节点，复用已有 Docker、代次和文件同步。节点丢失时先隔离旧节点，确认命令终止并核对同步清单，再恢复原节点。不同节点不能接管仍有容器或不明确文件状态的工作区。管理员跨节点重建需要转到所属节点，API 不能直接操作远端 Docker。
- [对象归档](../backend/app/cluster/objects.py)只处理已注册产物和上传文件，上传不可变对象后提交清单。恢复先校验大小与摘要，输出到不存在的新路径。集群仍需要共享持久目录承载可写文件、技能、基线、日志等。无 S3 时保留共享目录流程。当前未提供整个工作区自动跨节点水合或无损自动迁移。

## 3. 安装和部署

集群 schema v3 初始关闭新 Run。部署后先运行 `python -m app.cluster rollout` 查看当前 revision，设置租户预算，通过预检后按[发布手册](../ops/cluster/README.md)逐档开放。未放行时准入返回 429，已有事件查询和取消可用。以下分进程命令用于自建编排。

同一代码版本构建 API、Worker、Scheduler。单机继续使用原有入口。建议集群使用独立数据库、独立运行账户、私有网络、托管密钥及统一的日志和备份策略。只在 Worker 提供 Docker，API 与调度角色不得挂宿主 Docker socket。生产切流前确认命令隔离、网络出口、文件和凭据边界。

在 `backend/` 为隔离 Python 环境安装 `python -m pip install -e ".[cluster]"`。按 [环境示例](../backend/.env.cluster.example) 给每个进程注入配置。默认读取工作目录的 .env，示例文件不会自动生效。新库和导入库走不同路径。以下命令假定已注入密钥、DSN、共享根目录和对应角色配置。

```powershell
# 新的空库，只在部署作业执行一次
$env:RUNTIME_ROLE = "api"
python -m app.cluster migrate

# API，按原后端端口启动。不同副本由部署环境分配地址
python -m uvicorn app.main:app --host 0.0.0.0 --port 8100

# 单独的调度进程
$env:RUNTIME_ROLE = "scheduler"
python -m app.cluster scheduler

# 每个执行节点单独运行，使用持久的节点名称
$env:RUNTIME_ROLE = "worker"
$env:RUNTIME_NODE_ID = "worker-01"
python -m app.cluster worker
```

- PostgreSQL 15 已在隔离容器验证。迁移账户需要建表、函数、触发器和索引权限。运行账户只授予必要的数据、序列和函数权限。服务启动检查 schema 版本及摘要，拒绝不一致的代码。每次变更 schema 应增加新的版本迁移，禁止在已应用的库上直接改校验和。
- 只启动一个调度进程，建议由进程管理器自动重启。每个 Worker 节点一个进程，稳定名称配合数据库角色锁。扩容先看运行队列最老年龄和模型余量，缩容先停止领取并等待排空。SIGTERM 后进程限时等待，部署终止宽限期要覆盖租约和工具清理。API 不能执行 Worker 命令。
- `STORAGE_ROOT` 及 `BUILT_IN_SKILLS_DIR` 在集群各进程中映射到相同共享存储路径。确认并发读写、原子重命名、文件权限和宿主挂载可见。PostgreSQL 和在线文件同一批次备份，启用恢复演练。对象桶需配置独立最小权限、版本保留和清理策略。
- API 进程仍监听原配置端口。反向代理关闭 SSE 缓冲，空闲超时留出心跳余量。不要直接沿用仅管理单机后端的 run.py / run_dev.py 来编排集群。

## 4. 配置、容量和回退

| 配置 | 默认值 | 用途与回退 |
| --- | --- | --- |
| RUNTIME_ROLE | standalone | api、worker、scheduler 启用集群，回退前先排空并核对数据 |
| RUNTIME_POSTGRES_DSN / RUNTIME_NODE_ID | 空 | 集群 DSN，Worker 必须有稳定节点名 |
| RUNTIME_DB_POOL_SIZE | 16 | 每进程业务连接上限。另有最多 3 个控制连接、2 个事件连接及 1 个后台角色锁连接 |
| RUNTIME_CLAIM_BATCH | 16 | 每次领取上限，1 到 64。设 1 可逐个领取 |
| RUNTIME_ADMISSION_SLOTS | 8 | 每个 API 的独立准入线程和连接上限，范围 1 到 32。另计入数据库连接预算。降低该值可以限制并行写入，变更需重启 API |
| RUNTIME_ADMISSION_BATCH | 32 | API 合并已持久化且内容未变的普通请求，每批最多 64 个，设 1 回退逐条提交。幂等键、回调、恢复提问、子任务及超过 32768 字符的消息走逐条路径 |
| RUNTIME_RECOVERY_ATTEMPTS | 2 | 每个调度记录最多重新排队次数，0 到 10。设 0 关闭自动接管，仍终结超时任务 |
| RUNTIME_LEASE_SECONDS | 60 | 认领租约，按数据库时间续期。不能短于实测的长尾停顿 |
| RUNTIME_QUEUE_CAPACITY / RUNTIME_TENANT_QUEUE_CAPACITY | 2048 / 256 | 全局及单平台或独立用户的同时排队上限，含准入中。需要接收更大瞬时突发时结合最迟启动时间调大 |
| RUNTIME_QUEUE_DEADLINE_SECONDS | 120 | 最迟开始窗口。排队超时显式失败 |
| MAX_CONCURRENT_AGENT_RUNS | 128 | 每个进程的本地限制。Worker 默认预留约 1/8 给子任务 |
| MAX_CONCURRENT_LLM_REQUESTS_PER_PROVIDER / LLM_QUEUE_TIMEOUT_SECONDS | 32 / 10 | 本地请求槽及等待上限 |
| RUNTIME_PROVIDER_SLOTS / RUNTIME_PROVIDER_RPM / RUNTIME_PROVIDER_TPM | 32 / 0 / 0 | 每个上游地址的集群预算，RPM、TPM 为 0 时关闭对应维度。并发额度仍有效 |
| RUNTIME_SANDBOX_SLOTS | 16 | 每个集群 Worker 同时执行的 shell 命令数。仍使用 fail-closed Docker，不允许回退到本机执行 |
| RUNTIME_S3_BUCKET / RUNTIME_S3_ENDPOINT | 空 | 桶为空关闭归档。使用 SDK 默认凭据链。清空配置前确认存量归档可恢复 |
| AGENT_EVENT_BATCH_SIZE | 32 | 单机合并不同 Run 的增量，集群合并不同 Run 的非终态事件。设 1 回退逐条事务。集群批写逐行核验各自租约，拒绝失效写入 |
| AGENT_SUBSCRIBER_QUEUE_BYTES | 4194304 | 每条在线订阅按序列化字节限制，范围 65536 到 67108864。另有单机 4096 条、集群 256 条上限，超限断开后按游标恢复 |
| AGENT_EVENT_PRUNE_INTERVAL_SECONDS | 5 | 空闲清理间隔，积压时每 32 批短暂停顿。AGENT_RUN_EVENT_RETENTION_SECONDS 默认 86400，设 0 关闭过期清理 |
| SESSION_CACHE_ENTRIES / SESSION_CACHE_BYTES / SESSION_CACHE_TTL_SECONDS | 256 / 134217728 / 900 | 空闲强引用缓存。条数或字节预算为 0 禁用强引用，字节为序列化估计，不能替代 RSS 监测 |
| APP_DEBUG / AUTH_SECRET_KEY / CAPABILITY_SECRET_ENCRYPTION_KEY | 单机默认不变 | 集群必须关闭调试并配置密钥。新库另需配置非默认 AUTH_SYSTEM_ADMIN_PASSWORD。保留原加密密钥以读取历史 |

按 60 秒平均 Run、每次调用 8 秒、每 Run 3 次调用、每次 2,500 tokens 估算，3,000 活跃 Run 需要约 50 Run/s、1,200 路模型流、9,000 RPM、2,250 万 TPM。模型平均每秒 10 帧时约 12,000 条事件/s。若每条序列化 512 B，全天持续该负载约 531 GB 净载荷，实际按峰值持续时间核算。模型同时占比、Token 和命令分布均须替换成生产画像。只在资源预算允许时放大队列与并发。

按每进程默认 128 槽和预留 16 个子任务槽估算，如果全部在跑普通任务，按 70% 目标利用率并留出一个故障节点，1,000 路需要约 14 个执行进程，3,000 路约 40 个执行进程。这里只估算执行槽，单进程模型上限 32 和集群单地址上限 32 仍会限制实际推理能力。40 个进程按每进程 16 + 3 + 2 + 1 个数据库连接估算，峰值连接预算已达 880，尚未计 API、调度器、迁移和维护。部署前按实际利用率调整池大小。角色锁依赖会话级连接，不能让事务池代理在多次心跳间切换该连接。不要把本机 5 进程实验配置照搬为生产规格。

## 5. 切换、演练和回滚

### 5.1 从单机迁移

1. 确认两端使用相同代码和会话格式。先用只读备份演练。冻结入口、定时触发、跨会话投递和后台任务，停止新增工具与推理，排空 queued、running 和在途文件操作。核对 waiting_input 仍有对应的提问。完成容器文件同步和回收，保留待人工核对的工作区。
2. 停止旧服务。备份 SQLite 及其 WAL 的一致性快照、sessions、工作区、技能、外部挂载、配置与密钥引用。保留原始副本，使用复制件演练。禁止在运行中的库上只复制主数据库文件。将可写文件复制到集群共享卷并核对数量、摘要、权限和绝对路径。导入器不会传输工作区文件。
3. 目标是空的 PostgreSQL 专用数据库。存量导入会自行初始化 schema，**不要先执行新库的 migrate 去创建默认账户**。目标有数据、源表不兼容、未排空、提问状态缺失或游标不一致时中止。数据导入在一个事务内完成，大库先评估离线窗口、WAL、磁盘余量和超时。

```powershell
$env:RUNTIME_ROLE = "api"
python -m app.cluster import-sqlite --source D:\frozen\aethercore.db --sessions D:\frozen\sessions
```

4. 抽查平台及身份归属、活跃唯一约束、历史消息与上下文版本、最近工具回执、计划下次触发时间、待处理的跨会话消息、历史 SSE 序号及文件清单。对照导入行数，未核准前不要在两端同时启动调度器。不得双写或双执行。
5. 先用新测试租户做无副作用验证，再按完整工作区灰度。按 1%、5%、25%、50%、100% 提升新请求比例，每次至少观测 30 分钟且覆盖实际高峰。百分比需按租户或完整工作区稳定路由，不能将同一会话随机发送到新旧两套存储。旧端继续处理的租户需要独立的数据边界。当前导入器仅支持整个库停写迁移，分租户增量复制与流量路由需在投产前另行部署验证。

### 5.2 运维动作

- 存活探针用 `GET /api/v1/health`，集群中 sandbox.mode 为 worker。就绪探针用 `GET /api/v1/health/ready`。API 排空或探测超时、数据库处于恢复、最近 15 秒没有调度器或没有 Worker 心跳时返回 503。成员心跳间隔约 3 秒。就绪不能证明特定绑定节点可用或上游配额充足。
- 为每个 API 进程设置独立的 `AETHERCORE_CONTROL_FILE`，默认不落控制文件。仅受信运维进程读取其 token 并通过 `X-Aethercore-Control` 获取 `GET /api/v1/internal/lifecycle/metrics`。不要向公网开放控制路径。计时桶按毫秒给出各区间次数，最后一个桶为溢出。进程重启后重新累计。API 快照含本进程计数与共享数据库队列数据。runs.cluster.members 包含在线 Worker 与 Scheduler 随心跳提交的低基数指标。按不同 API 副本独立采集本地数据，集群数据避免重复累计。重点观察 io_queue、db_checkout、db_control_checkout、event_loop_lag、event_commit、provider_queue、workspace_capture、workspace_hydrate。
- 发生模型限流时先减小交互外的接收量，核查上游 RPM、TPM 和当前并发预留。检查最老积压和预计等待，预算不足时快速拒绝新请求，避免自动重复提交。监控数据库连接池、锁等待、WAL、复制延迟、队列和最早可清理时间。过期事件连续两个清理周期增长、租约丢失、重复终态或工作区同步失败时暂停放量。
- 恢复单个归档对象使用下方命令。目标父目录需存在并支持硬链接。输出经过摘要校验后再人工对照源清单，禁止直接覆盖在线文件。

```powershell
python -m app.cluster restore-artifact --workspace "$env:WORKSPACE_ID" --path work/result.csv --destination D:\restore\result.csv
```

### 5.3 租户策略和故障核对

升级 PostgreSQL v1 或 v2 时先冻结准入并排空，停止旧进程，使用原有备份工具备份数据库和共享目录。运行 `python -m app.cluster migrate` 补齐 [002.sql](../backend/app/cluster/002.sql) 和 [003.sql](../backend/app/cluster/003.sql)，所有角色使用同一版本和相同的共享密钥。启动摘要校验不允许混跑。新备份工具要求已有 v3 灰度表。单机默认行为、端口和 HTTP 请求格式保持不变。

以下命令仅在已注入集群环境的受控运维终端执行。租户取会话的平台 ID，无平台时取内部用户 ID。队列上限为 0 时继承全局租户默认值，执行上限和日预算为 0 时分别关闭该维度。全局限制继续生效。更新策略不会清空当天账本和调度进度，也不会抢占执行中的任务。

```powershell
python -m app.cluster set-tenant --tenant platform:42 --weight 2 --max-queued 128 --max-active 80 --daily-tokens 5000000
python -m app.cluster tenant-report --tenant platform:42
# 恢复默认策略
python -m app.cluster set-tenant --tenant platform:42 --weight 1 --max-queued 0 --max-active 0 --daily-tokens 0
python -m app.cluster pending
# 隔离原执行者，按业务幂等键查证下游，完成必要补偿后记录核对工单
python -m app.cluster resolve --run-id "$env:RUN_ID" --resolution "INC-1234"
```

终态仍有 executing 工具回执时，数据库在释放调度行前登记待核对记录，冻结该会话的后续准入和原始事件清理。关注 `runs.cluster.unresolved_effects`。pending 按时间返回最早 100 条。resolve 只记录核对依据并解除限制，不修改原工具回执或重放调用。禁止在工单引用中包含凭据或请求正文。

### 5.4 回滚顺序

- 新端未接受业务写入时，关闭新端调度器与 Worker，确认无在途副作用，将原始配置、文件卷和 SQLite 一起切回，恢复一个 standalone 进程。
- 新端已有写入时，冻结准入与自动触发，等待在途执行完成，快照 PostgreSQL 和在线卷。**保留新库并回退到兼容该 schema 的应用构建**。当前无自动反向导出，不能直接重启旧 SQLite 服务接流。首次发布需准备兼容的修复构建。若必须回到单机，先开发并演练反向导出，逐条核对新增事件、等待状态及工具结果。
- 发现重复副作用、数据越权、事件缺口、有写入的旧节点无法隔离或文件同步不明时立即冻结对应租户，隔离执行节点，保全账本与容器，再由业务核对后补偿。不可用的节点不等于已停止的节点。

## 6. 验证记录和放行门槛

### 6.1 复现方式

在隔离环境安装开发和集群测试依赖。测试需要本地 Docker 的 postgres:15-alpine 镜像，仅监听本机随机端口，数据库目录使用内存盘，容器结束时清理。S3 测试使用 moto。命令在 backend 下执行。

```powershell
python -m pip install -e ".[dev,cluster,cluster-test]"
$env:AETHERCORE_DISABLE_MODELS_FETCH = "true"
# Windows 长路径受限时用短且未使用过的临时目录，pytest 会清理所传目录
$testRoot = "../.runtime/pt-" + [Guid]::NewGuid().ToString("N").Substring(0,8)
python -m pytest -n 4 tests --basetemp=$testRoot
$env:AETHERCORE_CLUSTER_TESTS = "1"
# 同时启用真实沙箱测试需要本机 aethercore-sandbox:latest 镜像
$env:AETHERCORE_DOCKER_TESTS = "1"
python -m pytest -n 0 tests/test_cluster_runtime.py tests/test_workspace_sharing_docker.py

# 本机隔离压测，已有镜像时可跳过 build
python -m eval.docker_cluster --build
python -m eval.docker_cluster --runs 1000 --nodes 4 --tenants 10 --rate 16.67 --frames 135 --delay 0.5 --subscribe --check-latency --output ../.runtime/eval/docker-1k.json
python -m eval.docker_cluster --runs 3000 --nodes 5 --tenants 30 --rate 50 --frames 12 --delay 5 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-3k.json
python -m eval.docker_cluster --runs 400 --nodes 4 --tenants 10 --rate 25 --frames 250 --delay 0.1 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-400-fast.json
python -m eval.docker_cluster --runs 1000 --nodes 5 --tenants 10 --rate 35 --frames 380 --delay 0.1 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-1k-fast.json
python -m eval.docker_cluster --runs 1000 --nodes 5 --tenants 10 --rate 35 --frames 380 --delay 0.1 --batch-size 128 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-1k-batch128.json
python -m eval.docker_cluster --runs 1000 --nodes 5 --tenants 10 --rate 35 --frames 380 --delay 0.1 --batch-size 128 --db-pool-size 6 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-1k-fast-final.json
python -m eval.docker_cluster --runs 5000 --nodes 6 --tenants 50 --rate 50 --frames 21 --delay 5 --batch-size 128 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-5k.json
python -m eval.docker_cluster --runs 5000 --nodes 6 --tenants 50 --rate 50 --frames 21 --delay 5 --batch-size 128 --db-pool-size 6 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-5k-pool6.json
python -m eval.docker_cluster --runs 1000 --nodes 6 --tenants 10 --rate 0 --frames 12 --delay 3 --batch-size 128 --db-pool-size 6 --admission-batch 32 --min-peak-seconds 8 --subscribe --check-latency --output ../.runtime/eval/docker-1k-instant.json

# 以下旧版命令在主机运行 Worker，仅 PostgreSQL 使用 Docker
python -m eval.cluster_burst --runs 32 --nodes 2 --delay 0.25 --output ../.runtime/eval/pg-burst-32.json
python -m eval.cluster_burst --runs 1000 --nodes 4 --delay 25 --output ../.runtime/eval/pg-burst-1000.json
python -m eval.cluster_burst --runs 3000 --nodes 5 --delay 55 --output ../.runtime/eval/pg-burst-3000.json
python -m eval.cluster_burst --runs 1000 --nodes 4 --delay 25 --subscribe --output ../.runtime/eval/pg-stream-1000.json
python -m eval.cluster_burst --runs 1000 --nodes 4 --rate 16.67 --frames 12 --delay 5 --subscribe --output ../.runtime/eval/pg-paced-1000.json
python -m eval.cluster_burst --runs 1000 --nodes 4 --rate 16.67 --frames 12 --delay 5 --subscribe --check-latency --output ../.runtime/eval/pg-gate-1000.json
```

默认压测只有在达到目标峰值、全部完成、终态和游标正确、启用的订阅全部收到完成事件时才以 0 退出。开启 `--check-latency` 后还校验服务准入 P95 ≤ 200 ms 和创建至开始 P95 ≤ 1 s，定速模式同时校验计划到达到确认 P95 ≤ 200 ms。仅延迟未达标时返回 2。事件可回放延迟、外部网络与实际业务成功率需要独立验收。

在 Windows 使用短临时目录重跑全套后端测试，847 项通过，33 项跳过。另显式启用 PostgreSQL 和 Docker 的两份测试文件共 30 项通过。独立测试包括以下路径。

- 并发领取和过期认领回收、旧 epoch 拒写、同一批次混合有效和失效租约、断连后丢弃失效连接、同键不同消息或网络参数冲突。
- 8 线程同时竞争全局和租户容量，跨批领取按 1 比 3 权重分配，跨地址日预算、重复结算、未知回执冻结和解除、已输出事件及过期账本阻止接管。续租按反向顺序传入并与事件提交并发 15 轮。单独注入死锁与断连，验证只重试确认回滚的批次。
- 独立 Worker 和 Scheduler 启动，另一 API 进程冷启动、就绪探测和受保护指标读取、取消执行。另一次强制终止 Worker 后手动推进数据库租约到期，确认替代进程从无输出的首轮检查点恢复，用户输入、开始事件和终态各一条。未模拟数据库主备切换和长时间网络分区。
- 子任务与父任务共用工作区，错误节点无法领取，子任务完成时无内存监听器也能取得结果。模型额度结算、暂停恢复、临时 SQLite 导入、模拟 S3 恢复校验。
- PostgreSQL 模式下在真实 Docker 运行命令、写入和同步工作区文件，其他节点回收请求被拒绝。单机真实容器重建后保留变更和删除记录。此组仅验证功能。

### 6.2 本机实测及复测方法

用 [Docker 入口](../backend/eval/docker_cluster.py)为每轮复制 app 和 eval，挂载只读副本。PostgreSQL 15 与 Linux 执行容器共享仅有回环的网络，未暴露端口。应用进程为非特权用户，不持有 Docker socket。数据库使用 2 GiB 内存盘，两个容器分别限制 3 GiB、5 GiB 内存。镜像构建可复用本机 `.runtime/linux-wheels`。模拟模型通过进程内 HTTP 传输返回正文、结束帧和用量帧，不调用外部模型。

[负载发生器](../backend/eval/cluster_burst.py)预建会话，等 Worker 就绪后按计划发起请求。准入计时从获得客户端并发槽开始，计划到达至确认还包含发生器排队。启动延迟从 Run 创建至 Worker 开始执行。事件延迟从引擎生成事件至接收数据库提交确认，包含终态写入前的会话收尾。每 200 ms 左右采样运行数。每条订阅允许历史与在线帧重叠，按序号去重并核验连续性和唯一终态。

以下按迭代次序记录。低频组每路 12 个正文帧，间隔 5 秒，千路组每秒 16.67 次到达，三千路组每秒 50 次到达。密集组每路 135 帧，间隔 0.5 秒。Windows 组仅数据库在容器中，用于追溯瓶颈。Docker 组为全容器复测。工作负载、主机调度和运行环境有差异，不能把全部改进归因于某一项优化。

| 环境与负载 | 租户 | 完成 / 峰值 | 准入 P95 ms | 到达至确认 P95 ms | 启动 P95 s | 250 ms 内提交 | 结论 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Windows 旧实现低频 | 1 | 1000 / 1000 | 693.42 | 701.50 | 1.76 | 未测 | 超时 |
| Windows 快照复用和批量领取 | 1 | 1000 / 1000 | 8.19 | 18.58 | 0.23 | 99.99% | 短测通过 |
| Windows 共用 I/O 队列 | 1 | 3000 / 3000 | 29.91 | 34.48 | 0.48 | 48.63% | 事件超时 |
| Docker 事件独立连接池 | 1 | 3000 / 3000 | 18.22 | 24.30 | 0.20 | 99.21% | 短测通过 |
| Docker 密集 | 10 | 1000 / 1000 | 11.80 | 15.29 | 0.12 | 99.82% | 146000 条事件，短测通过 |
| Docker 低频 | 30 | 3000 / 3000 | 21.19 | 28.06 | 0.21 | 98.81% | 事件超时 |
| Docker 收尾优化后 | 30 | 2998 / 3000 | 38.51 | 49.92 | 0.39 | 97.78% | 批写遇到死锁，2 个失败 |
| Docker 续租按序加锁 | 30 | 3000 / 3000 | 39.53 | 49.54 | 0.28 | 98.47% | 事件超时，事件死锁 0 |
| Docker 将同步读取移出事件循环 | 30 | 3000 / 3000 | 31.36 | 38.52 | 0.24 | 99.39% | 低频短测通过 |

后两轮使用共享临时密钥加密快照。批量续租对到期候选按 run_id 排序加锁，遇到被占用的行留到后续心跳。事件批写只允许在 PostgreSQL 明确报告死锁回滚时重新核验并重试一次。观测到死锁重试也判为压测失败。最后一轮共 136.67 秒，连续采到 3000 running 共 11.57 秒，确认 69000 条事件、3000 笔模型结算和 3000 个订阅终态，正文峰值 711 条/秒。

前述迭代逐步增加检查。当前工具要求全部完成、达到目标峰值、每个订阅收到终态、无游标缺口、实测事件数与库内一致、每 Run 一笔模型预留结算和无事件死锁。开启 `--check-latency` 后，准入及定速组到达至确认 P95 均不能超过 200 ms，创建至开始 P95 不能超过 1 s，至少 99% 的事件必须在 250 ms 内提交。完整性失败返回 1，延迟失败返回 2。可通过 `--min-peak-seconds` 要求连续采到目标峰值。原始报告保存在本机 `.runtime/eval`。

压测使用真实引擎及 Worker 的 tick 和 execute 路径。为达到目标，队列、模型配额、进程并发、超时和租期均高于默认。没有包含 HTTP 代理、真实 SSE 网络、真实工具、生产模型、持久磁盘、持续调度巡检或跨机流量。预建会话全部命中快照复用，写入型回调、长历史会话和集中突发仍需独立验证。

### 6.3 高频正文帧

以下测试使用 10 个合成租户，每路间隔 100 ms。模拟模型在消费下一帧前等待引擎处理，因此实际吞吐会随背压降低。峰值按库中正文事件的 created_at 按自然秒聚合，不等同于持续吞吐。前两轮与本机常规回归有部分重叠，不能把全部差异归因于批次大小。

| 并发 | 每批上限 | 正文帧 / Run | 峰值持续秒 | 正文峰值 / 秒 | 事件总数 | 准入 P95 ms | 启动 P95 s | 250 ms 内提交 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 400 | 32 | 250 | 14.08 | 3710 | 104400 | 15.30 | 0.13 | 99.92% |
| 1000 | 32 | 380 | 48.90 | 8340 | 391000 | 114.11 | 0.52 | 97.63% |
| 1000 | 128 | 380 | 26.37 | 8512 | 391000 | 36.75 | 0.20 | 99.72% |
| 1000，最终版业务池 6 个 | 128 | 380 | 25.82 | 8511 | 391000 | 52.96 | 0.22 | 99.59% |

四轮的正文条数、已提交事件数、终态、订阅和模拟用量结算均符合预期。三轮千路测试的 Run P95 分别为 90.30 秒、63.50 秒和 64.04 秒。首轮满载时间更长，原因包括消费变慢和生成被背压。集群试点可对照测试 `AGENT_EVENT_BATCH_SIZE=128` 和默认 32。每批最多接收每个 Run 一条事件。包含大工具输出时必须另测批次字节、锁等待和重连成本，不能直接将本机参数用于生产。

### 6.4 五千并发与集中提交

五千路组使用 6 个 Worker 和 50 个合成租户，每秒 50 个请求，每路 21 个正文帧，间隔 5 秒。集中提交组在同一时刻安排 1000 个请求，发生器同时允许 64 个服务调用，使用 6 个 Worker 和 10 个租户，每路 12 帧，间隔 3 秒。两类测试都将事件批次上限设为 128。

| 负载 | 连续峰值秒 | 准入 P95 ms | 到达至确认 P95 ms | 启动 P95 s | 250 ms 内提交 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5000 路，分散心跳 | 17.33 | 37.91 | 50.66 | 0.24 | 97.56% |
| 5000 路，每 Worker 单个心跳任务 | 19.20 | 59.00 | 80.99 | 0.35 | 98.31% |
| 5000 路，终态优化，业务池 6 个 | 16.92 | 41.23 | 55.25 | 0.21 | 99.45% |
| 5000 路，最终批量准入及会话恢复，业务池 6 个 | 16.24 | 48.31 | 62.20 | 0.19 | 99.77% |
| 集中提交，共享准入与回放槽 | 37.57 | 763.79 | 6193.67 | 0.62 | 99.60% |
| 集中提交，独立准入槽 8 个 | 43.47 | 276.35 | 3125.28 | 0.42 | 96.32% |
| 集中提交，终态优化，独立准入槽 16 个 | 40.17 | 637.51 | 3848.70 | 1.28 | 99.52% |
| 集中提交，终态优化，业务池 6 个，独立准入槽 8 个 | 43.25 | 554.84 | 4641.39 | 1.01 | 99.25% |
| 集中提交，按 32 条合并准入 | 47.76 | 378.88 | 4335.47 | 2.12 | 99.54% |
| 集中提交，合并恢复查询和全局容量检查 | 43.45 | 209.58 | 2160.63 | 0.39 | 99.86% |
| 集中提交，准入上限调至每批 64 条 | 46.13 | 619.31 | 4085.42 | 1.00 | 99.29% |
| 集中提交，业务池 4 个，准入每批 16 条 | 48.55 | 308.39 | 2896.44 | 0.60 | 99.79% |
| 集中提交，业务池 6 个，准入每批 32 条复测 | 43.61 | 191.41 | 2143.35 | 0.90 | 99.92% |

四轮五千路均核对了 5000 个运行终态、5000 个订阅终态、160000 条事件、5000 笔模拟用量结算，未发生事件死锁。第三轮总时长 224.41 秒，正文峰值 1447 条/秒。该轮同时改变了收尾逻辑和连接池配置。最后一轮复验使用合并准入与会话查询的版本，总时长 217.24 秒，正文峰值 1271 条/秒，Run 耗时 P95 为 128.24 秒。后两轮通过了延迟门槛。

集中提交要额外看计划到达至确认，它包括发生器等待 64 个并发提交槽的时间。即使服务端准入达标，用户也可能已等待数秒。运行时重点检查 `admission_queue`、`db_admission_checkout`、`dispatch_reserve` 和 `dispatch_claim`。工具的 `--admission-slots`、`--db-pool-size`、`--batch-size` 分别控制压测 API 准入连接、各进程业务连接和事件批次上限，默认 8、10、32。实际部署业务池默认 16。扩大准入池可能增加锁等待，复测时保持请求量、到达率和并行 Worker 数不变。

成功终态走条件提交前会核对快照指纹，在事务内再次核对修订、租约、运行状态和未提交尝试。条件不满足时回到完整历史恢复流程。检查 `terminal_snapshot_reused`、`terminal_durable` 和 `event_durable`，不能只统计执行 SQL 的耗时。每个 Worker 使用单个心跳任务，分批检查最多 512 条租约。心跳异常或租约丢失应停止放量并核对 `heartbeat_errors`、`leases_lost` 与 `lease_check`。

批量准入使用 API 进程内队列，等待者受在途提交上限约束。每批调用一次数据库函数。全局准入事务锁仍然存在，容量足够时只做一次全局检查，接近上限时逐条复核，始终逐条核对租户容量和会话归属。批内业务拒绝不影响其他请求。系统异常回滚整批，提交结果未知时不能自动重试。通过 `--admission-batch 1` 对照逐条路径。集中提交的准入 P95 还未稳定降到 200 ms 以内，达到突发流量验收前应保持限流，不能以短时间内同时处于 running 状态的数量推断可瞬时接收的请求量。

本机最终报告位于 `.runtime/eval/pg-linux-1k-fast-final.json`、`.runtime/eval/pg-linux-5k-final.json` 和 `.runtime/eval/pg-linux-1k-instant-final.json`。最后一组速率参数为 0，脚本只约束服务内准入、创建至启动和事件提交，未对发生器排队设置通过阈值。

### 6.5 投产前的执行清单

下表为生产放行条件。短时模拟通过不能替代长稳、过载和故障演练。

| 顺序 | 具体工作 | 验收及停止条件 |
| --- | --- | --- |
| 1 数据正确性 | 以两套 API 和两套 Worker 对同会话同时提交、同键不同内容、并发回答和取消。注入认领后崩溃、工具发出后崩溃、断网和旧进程恢复。按 Run 核对账本、事件和下游回执 | 零已确认事件缺失，零旧租约写入，零跨租户读取。可安全接管的任务在两倍租期内重获领。出现未知副作用立即隔离 |
| 2 准入和事件 | 在独立主机重放固定到达率。从 32、128、256、500 到 1,000，分别记录准入并发、准入锁等待、连接池等待、会话修订和提交时延。结合负载调节副本、池和批次，验证热点租户。单独测每秒 4,000、12,000 条增量，含大工具输出 | 正常接纳和平台成功率分别 ≥ 99.9%，交互准入 P95 ≤ 200 ms，队列 P95 ≤ 1 s，事件产生至可回放 P99 ≤ 250 ms。超过门槛就停止加压，先定位瓶颈 |
| 3 外部依赖 | 以实际模型池、租户分布、上下文大小与计费上限测量首字延迟、并发流和限流重试。按 10% 工作区执行命令测试冷启动、挂载、并发写和未同步文件。验证 10,000 条 HTTP SSE 连接的慢读与集中重连 | 预算不透支，模型与命令槽可回收。所有断流都能从客户端最后确认游标续传或给出明确过期响应。旧节点未隔离前不可转移容器 |
| 4 千级长稳 | 真实活跃并发 1,000、3,000、5,000 分档。预热后每档至少 30 分钟，目标档连续 48 小时。移除一个 Worker，再压至两倍到达率，记录拒绝和恢复曲线 | 每档都满足性能和正确性条件，过载有界拒绝，回落后积压排空。跨过存储保留期后内存、WAL、磁盘和待清理量可控。完成备份还原与回退演练才允许灰度 |
| 5 数万挑战 | 通过上档后，分别压 10,000 和 30,000 活跃 Run，核算租户优先级、共享账户配额、长尾工具、事件归档、工作区分片及通知扇出 | 分别提交成本、峰值、稳态、故障余量与恢复数据。没有实测前不宣称支持 |

仍需完成跨工具轮次和父子等待恢复、外部业务补偿演练、远端节点隔离和受控工作区重建、完整 PostgreSQL 契约回归、生产值班通道联调与写入后反向迁移。以上未验证路径暂不放行真实流量。
