# AetherCore 灰度发布手册

适用于独立 Linux 灰度环境，构建目标可选 amd64 或 arm64。先用独立租户和空库接入低风险会话。单机 SQLite 的原入口、端口和数据路径不变。旧会话整库迁移、工作区接管和真实负载验收见[运行手册](../../docs/runtime-rollout.md)。本目录覆盖一套 API、一个 Scheduler、一个或多个 Worker、一套 PostgreSQL 15、Nginx 和监控服务。数据库与入口各为单实例，首批灰度需要接受维护窗口和单点故障风险。若要求无停机或自动主库切换，需先在目标平台接入冗余入口及高可用数据库并重做恢复演练。

## 1. 构建和隔离验证

如果业务需要同时向同一个模型上游发起请求，给 `release.py … open` 增加 `--min-model-slots N`。在默认冗余策略下，`--limit 1000 --min-model-slots 1000` 要求千路在途且预留最大一个故障域后仍有 1000 个模型槽。预检按剩余 Worker 模型槽计算，若上游并发预算非零再取两者较小值。各角色需使用一致的上游配置。省略该参数或传 0 延续原有检查。目标仅对本次放量预检生效，不能证明上游真实吞吐、RPM、TPM、多进程同宿主故障或网络容量。使用新参数前需用当前代码重新构建包含 check.py 的镜像。

从仓库根目录执行。需要 Python 3.11+ 和 Docker Compose 2.20+（优先 docker compose，可回退到独立 docker-compose），验证环境使用 Docker Desktop Linux 容器。构建脚本只收集 Python 源码、SQL、内置技能文档及指定的运维文件，镜像基于固定摘要，Python 依赖按目标架构锁定 Linux wheel 和 SHA-256。更新依赖时在可信构建机重新下载并审核完整 wheel 集，更新锁文件后重跑隔离测试。生产使用通过验证的同一镜像，归档发布版本和镜像摘要。

```bash
python ops/cluster/build.py aethercore-canary:verify --wheels .runtime/linux-wheels
python ops/cluster/verify.py --image aethercore-canary:verify
```

没有本地 wheel 时，可在联网构建机去掉 `--wheels .runtime/linux-wheels`。隔离验证只在随机 Compose 项目内执行，网络为 internal，不映射宿主端口，不挂 Docker socket。使用内置模拟模型和告警接收端。完成后清理两个测试项目及其临时卷。检查覆盖生产配置渲染、数据库初始化、HTTP 登录、会话、429、SSE 及回放、Worker 下线和恢复、告警投递、备份完整性、恢复后启动、拒绝覆盖非空库与损坏检测。独立的 Docker 沙箱专项测试见后端测试集。

### 跨架构与离线交付

构建默认仍为 amd64。ARM64 使用相同 Dockerfile 和已固定的多架构镜像索引。在目标架构的可信构建机上按对应锁文件下载二进制包。跨架构构建时需提供目标平台 wheel 和 BuildKit 仿真能力。模拟运行不能替代原生压测。

```bash
python3.11 -m pip download --only-binary=:all: --require-hashes -r ops/cluster/linux-arm64.lock -d .runtime/arm-wheels
python ops/cluster/build.py aethercore:arm-release --arch arm64 --wheels .runtime/arm-wheels
python ops/cluster/bundle.py --arch arm64 --runtime aethercore:arm-release --db "$APPROVED_PG" --edge "$APPROVED_EDGE" --sandbox "$APPROVED_SANDBOX" --output .runtime/offline-arm
```

导出前确认四个镜像来源可信、版本和架构正确，数据库应为 PostgreSQL 15。携带同版本 ops/cluster 文件及输出目录，密钥单独交付。从独立可信渠道核对 SHA256SUMS 后，在目标机离线目录执行 `sha256sum -c SHA256SUMS` 和 `docker load -i images.tar`。在 release.py 的子命令前加 `--image-lock /path/to/images.json`，使用归档记录的不可变镜像 ID 并禁用拉取。保留 env 文件中的镜像占位值以便关流时解析配置。恢复时使用与备份一致的镜像身份；跨容器引擎迁移先在空环境验证。未指定清单时保留原有仓库摘要校验。旧版 Docker 引擎还需单独验证 Compose 特性和归档兼容性。

### HTTP 全链路验证

以下命令只用于专门的测试机，使用临时数据库卷和断外网 Compose 项目。模拟模型按固定时钟发帧，客户端经 Nginx 登录、创建独立会话、提交请求并逐帧检查游标、正文与终态。压测显式使用隔离环境的额度，不走生产 open。通过后另核对数据库落盘数量和结算。测试结束自动删除随机项目及其测试卷。

```bash
python ops/cluster/verify.py --image aethercore-canary:verify --streams 32 --workers 2 --frames 400 --interval .1 --rate 12 --tool-every 2 --hold 1
python ops/cluster/verify.py --image aethercore-canary:verify --streams 1000 --workers 5 --frames 300 --interval .5 --rate 15 --hold 30
python ops/cluster/verify.py --image aethercore-canary:verify --streams 1000 --workers 5 --frames 540 --interval 4 --rate 6 --hold 1800 --max-gap-ms 15000
```

`--rate 0` 令客户端同时提交，网关保留限流且 429 计为未通过。首帧耗时从客户端提交开始，包含指定的模拟帧间隔。`delivery_p95_s` 包含模型发帧到客户端解析之间的全部路径。`overlap_s` 和 `producer_overlap_s` 分别计算客户端收帧、模拟上游发帧的共同窗口（最早末帧减最晚首帧）。`--hold` 要求两者分别达标。通过 `--max-delivery-ms` 设置全体正文帧交付延迟 P95 上限，`--max-gap-ms` 设置单路相邻正文最大间隔上限，默认 0 表示只记录。选择门槛时计入发帧间隔。共同窗口包含帧间等待，不能证明每一秒都有进展。每 N 路工具测试调用一次只读目录列表，另行验证沙箱。单机多进程共享物理资源，无高可用保证。控制压力测试的持续时间与磁盘预算。

### 单机上线与后续扩容

额度配置本身不改变数据库结构。工具目录独立存储从迁移 005 开始，旧版与新版不能共用升级后的库。升级需要同时更新发布工具、Compose 和运行镜像。旧 env 中已有的正数额度继续生效。先关流排空再更新配置，所有进程使用相同的上游预算。不要在业务运行中直接缩减节点数。

- `MODEL_SLOTS`、`MODEL_RPM`、`MODEL_TPM` 分别控制同一上游的并发、每分钟请求和 token 预留。Compose 默认均为 0，逐项关闭固定上限。已有明确预算时仍应配置正数。租户日预算、执行租约和结算照常生效。单次预估超过非零 TPM 会直接报错，其他额度耗尽按队列期限等待。
- `LOCAL_MODEL_SLOTS` 默认每进程每上游 32，设为 0 时仅受进程连接池和执行资源限制。集群收到上游 429 后，当前进程对同一上游的新调用按 Retry-After 整数秒短暂退避（缺省 1 秒，最多 300 秒），超出等待期限则拒绝。监控区分 upstream_429、local_provider_rejected 和 provider_rejected。
- 单机默认 `LOCAL_WORKERS=1`。增加副本时给本机设置稳定的 `NODE_ID` 和 `FAILURE_DOMAIN`，例如 `node-a` 和 `host-a`。设置 `LOCAL_WORKERS=2`，清空 `EXPECTED_WORKERS` 或设置为 2。Compose 将启动两个容器，分别通过数据库角色锁获取 node-a、node-a-2，重启后复用可用编号。多机必须显式设置全局 EXPECTED_WORKERS，所有主机的完整节点名不能重叠。缩容前同步回收工作区并排空任务。复核连接预算，按副本拆分本机沙箱额度。
- `CAPACITY_POLICY=redundant` 是兼容默认值。明确接受单机失效停服时，可用 `capacity` 取消千路预检的最大故障域扣减。仍要求在线总主槽至少 1429 个、模型并发满足显式目标、数据库预算和健康检查通过。执行槽只代表配置上限。禁止为通过预检虚增槽数。
- `ALERT_WEBHOOK` 留空时使用监控容器标准输出记录告警及恢复，也可抓取指标。没有外部通知，需要安排日志采集或值守。提供地址时仅接受 HTTPS，原有投递失败重试保留。
- 回退前先关流并排空，回收多副本工作区，恢复原配置和对应镜像。旧版需要非零额度、单机单 Worker 和有效 HTTPS 告警地址。保留正式库与文件，禁止直接切回过期快照。

### 执行资源与故障域

- `API_RUN_SLOTS` 可单独设置 API 进程内同时处理的准入上限，留空继承 `RUN_SLOTS`（默认 128）。它与 Worker 执行容量、PostgreSQL 连接池、租户队列和上游并发是不同的限制。评估时分别观察 admission_rejected、cluster_admission_rejected、429 和排队时长，避免把瓶颈转移到数据库。撤销设置即可回退。
- `NODE_ID` 标识 Worker，`FAILURE_DOMAIN` 标识共同失效的一组 Worker。同一物理机的进程必须归入同一域。默认冗余策略下，千路放量要求每个 Worker 都显式上报故障域，并分别扣除主任务槽和模型槽损失最大的域。未配置时可启动和进行较小规模验证。该检查仅衡量执行容量，不保证数据、入口或调度器容灾。
- `STARTUP_SLOTS` 对应 `RUNTIME_STARTUP_SLOTS`，每个 Worker 默认最多 32 个任务同时从领取推进到首次获得模型配额；早退或取消释放名额。拥塞时任务继续留在共享队列。恢复旧的仅按执行槽限制的行为，可把它设为与 RUN_SLOTS 相同。同步关注最老排队时长和租户上限。
- `SANDBOX_SLOTS` 对应 `RUNTIME_SANDBOX_SLOTS`，默认 16。集群前台命令和后台任务共享同一节点预算，独立执行器不重复计费。多个 Worker 在同一宿主上时按宿主预算拆分各 Worker 槽位。更改需排空后更新全部相关进程。存量部署回退应使用与现有 schema 匹配的镜像。
- 监控按五分钟窗口输出首帧、推理总时长、队列、持久化、工具及 Shell 的样本与慢样本计数。阈值见 monitor.py 的 OBSERVE，不触发额外自动关流。
- 失联 Shell 仍占用工作区，排空、备份或重新放量前执行 `python -m app.cluster stale-jobs`。核对原执行节点、文件及外部副作用，确认命令不再执行后，使用 `python -m app.cluster reconcile-job --job-id JOB --resolution TICKET` 登记核对记录。状态保留 unknown，既不伪造成功也不重放。仅通过授权运维环境调用。

## 2. 生产环境准备

1. 将经过验证的镜像存入受控仓库，使用 `仓库路径@sha256:摘要`。在专用机器上准备 Git 同版本的 ops 文件、Docker CLI、沙箱镜像和 Compose。按 [release.env.example](release.env.example) 把配置存到仓库外的 `/etc/aethercore/canary.env`，仅发布账号可读。使用干净发布进程，避免同名 shell 变量覆盖 env 文件。禁止记录完整 Compose 配置、容器环境和控制文件。
2. 为数据库管理员、应用数据库角色、登录签名、凭据加密、初始管理员分别生成随机密钥，建议每项 32 随机字节以上，数据库密码使用 URL 安全字符。恢复必须复用凭据加密密钥。迁移命令仅在新库创建管理员，改环境变量不会更新已有密码。初次登录后轮换管理员口令。示例库使用非超级用户的库所有者，网络不发布数据库端口。隔离接入层与管理权限。
3. `PUBLIC_URL` 使用无尾斜线的 HTTPS 来源，外部负载均衡器在宿主机终止 TLS，保持 SSE 无缓冲，空闲超时至少 90 秒。仅反代 `127.0.0.1:18100/api/v1/`，拒绝 internal 路径。外层按可信身份或租户整组路由，白名单外的用户在此拦截。应用灰度仅限制 Run 的准入，登录和工作台等其他写接口仍可访问。默认入口总限速 200 请求/秒，突发 128，上传上限 64 MiB。监控端口 `127.0.0.1:19100` 只供内网采集。均可通过 env 调整端口。
4. 所有节点在宿主和容器内都使用相同绝对路径 `/srv/aethercore/storage`。预建专用持久目录并授权 UID/GID 10001 读写，多节点要求共享文件系统支持原子重命名。内置技能随镜像只读发布。`BACKUP_DIR` 指向独立加密磁盘的绝对目录，授权 10001，禁止放在数据目录内。另存异地、不可变副本和密钥。仅从可信备份介质还原，校验和用于发现损坏。
5. `NODE_ID` 使用稳定且唯一的节点名。`DOCKER_GID` 取 Docker socket 的宿主组号。仅 Worker 挂载宿主 `/usr/bin/docker` 与 socket。此权限可控制整台宿主机，使用专属执行机，不与无关服务混部，沙箱内部禁止挂载 socket。沙箱固定使用 Docker，禁用本地回退和默认网络，真实工具放行前实测权限、挂载和文件同步。API、调度、监控容器无 Docker 权限。
6. 设置模型 HTTPS 地址、模型名称、密钥、全局并发、RPM、TPM 和每进程模型并发。使用上游费用硬限额并按账号汇总多个地址的额度。限制 Worker 出口到批准的服务。启用外部告警时 URL 必须为 HTTPS，接受 JSON POST，配置值班通道并先测试触发和解除。真实模型费用和告警外发均需单独授权。

## 3. 初始化和放量

以下 Bash 函数在仓库根目录定义。部署全新的独立库才执行首次 migrate。已有库先按第 5 节冻结、备份并验证可恢复。禁止对待导入 SQLite 的空库执行带种子的 migrate。

```bash
release() {
    python ops/cluster/release.py --env-file /etc/aethercore/canary.env --project aether-canary "$@"
}
release migrate
release start
release preflight
release status
```

预检检查密钥区分、非默认生产配置、数据库角色与可用连接预算、磁盘余量、迁移摘要、灰度关闭、活跃任务清空、未知副作用、在线成员、入口探针、控制路径隔离及监控健康。生产 Worker 启动前检查 Docker 和沙箱镜像。首次部署要核对线上租户 ID，确认模型额度、节点量、入口白名单和成本阈值，再设置各租户队列、执行和 UTC 日 token 上限。下例的 ID、令牌预算和 revision 仅供演示。

```bash
docker compose --env-file /etc/aethercore/canary.env -p aether-canary \
  -f ops/cluster/compose.yaml -f ops/cluster/production.yaml \
  exec -T api python -m app.cluster set-tenant --tenant platform:42 \
  --weight 1 --max-queued 10 --max-active 20 --daily-tokens 1000000
release open --limit 20 --rate 2 --revision 0 --allow platform:42 --reason change-001
release status
release close --reason change-001-pause
```

首次开放或更换白名单使用 open，要求准入已关闭、在途已排空，并复查 status 的 revision。**仅调整并发和速率时使用 resize，切勿先 close。** 新版镜像和发布脚本必须配套部署，不能只替换宿主脚本。示例中的 7 应替换为 status 实际值。

```bash
release status
release resize --limit 100 --rate 20 --revision 7 --reason capacity-change
release status
```

resize 沿用当前租户名单，核对在线成员、容量、到期租约、未决副作用、数据库、网关与监控。预检失败不会写入。提交时在数据库中再次校验版本，并发关流优先，旧版本无法重新开门。降档不取消已有任务，超过新上限时暂停接纳新任务，直到有空位。操作返回异常或连接中断先查 status 确认是否已提交。此命令只调整准入，不能代替进程升级、迁移或工作区排空。更改后观察实际拒绝率和排队，回退使用最新 revision 和原限额。

明确替换租户名单时，重复 `--allow` 可指定多个租户。带平台身份的工作台用户按 platform 计量，包含 standalone 平台；仅无平台会话使用 user。租户名单替换生效，空名单不能开启。控制记录在 runtime_rollout_history。应用拒绝时返回 429 和 Retry-After。全局令牌桶以每秒 rate 补充，最多积累一秒额度。并发上限统计准备中、排队、已领取和执行中的全部 Run，含子任务和恢复应答。降额不会终止存量任务，关闭期间新子任务与恢复应答也会被拒绝。取消、已存在的幂等结果和事件回放保留。

| 放量上限 | 建议最短观测时间 | 范围 |
| --- | --- | --- |
| 20 | 30 分钟 | 内部低风险测试租户 |
| 100 | 2 小时 | 少量白名单 |
| 300 | 6 小时 | 覆盖业务高峰 |
| 500 | 24 小时 | 跨清理周期 |
| 1000 | 48 小时 | 稳态和故障余量验证 |

按档人工审批，不自动加量。任一正确性事故立即 close 并在外层冻结相关写入口。延迟和失败率超标停止升级，确认恢复后再降档开放。预检不会替代值班人员核对观测时长、实际外部额度和业务结果。

### 额外执行节点

默认冗余策略下，千路按每 Worker 默认 112 个主任务槽、70% 利用率估算，损失最大故障域后仍需 13 个 Worker。只有每个 Worker 各自独立时，14 个 Worker 才足够。三等份故障域至少需每域 7 个 Worker，失去一域后剩 14 个。预检采用在线心跳上报的槽数。以单 API、14 个 Worker、一个 Scheduler、业务池 6 和当前控制池计算，含维护余量需要 210 个可用数据库连接。示例主库 `PG_MAX_CONNECTIONS` 默认 240。三域共 21 个默认 Worker 需要 294 个可用连接，另计 PostgreSQL 保留连接和其他客户端。默认值无法通过该规模预检。先评估数据库内存和连接预算，再调整进程布局或连接上限。更改上限需停流排空并重建数据库容器，保留数据卷。回退到 240 前先缩减 Worker 并核对连接预算。预检输出模型并发上界，实际吞吐仍受 RPM、TPM、供应商与模型时长制约。

如已有私有 Docker Swarm，可在专用集群创建独立、可附加、加密的 overlay 网络，所有节点设置相同的 `CLUSTER_NETWORK` 和 `EXPECTED_WORKERS`，为每台机器单独设置稳定 NODE_ID。控制机在 release 函数的 `--project` 参数后、子命令前加入 `--distributed`。先在控制机 migrate，再在额外执行机上运行以下命令，最后在控制机 start。检查节点互通、网络隔离、同路径挂载、节点失联与恢复。远程节点只启动 worker，不在本地建立第二套数据库或调度器。

```bash
docker compose --env-file /etc/aethercore/canary.env -p aether-node02 \
  -f ops/cluster/compose.yaml -f ops/cluster/production.yaml -f ops/cluster/distributed.yaml \
  up -d --no-deps worker
```

## 4. 监控与告警

监控 /ready 检查最近 30 秒的采集和阻塞性故障。五分钟窗口内的 run_failures、admission_rejections、admission_latency、queue_to_start_latency、event_durable_latency 仍写入指标和告警，但不会单独使探针失败。告警缺失、节点失联等情况不能仅凭历史指标判断。监控数据过期、Worker 缺失、未决副作用、未知告警等仍会阻止调档。持续异常时由值守人员暂停扩容。

每 5 秒读取内部认证指标并检查 API 就绪。用现有采集系统抓取 `/metrics`，独立对采集失败、`aethercore_monitor_fresh != 1` 和 `/ready` 非 200 告警。进程自身中断时需要外部探活。另监测宿主资源、共享磁盘、PostgreSQL WAL 与备份年龄。控制 token 仅写入 API 和监控共享的专用卷。

- 5 分钟窗口检查交互准入 P95 200 ms、排队至启动 P95 1 s、事件持久化 P99 250 ms。按直方图阈值以上的样本比例判断。持久化完成与失败终态从数据库统计，失败或开放时拒绝比例超过 0.1% 触发。拒绝包含灰度外请求，需结合入口日志区分业务流量。
- Worker 缺失、就绪失败、最老排队超 5 秒、过期租约、工具结果未知、心跳异常、模型限流和结算异常均会告警。Webhook 字段为 service、firing、resolved，只发送规则名称。状态改变立即通知，持续故障 15 分钟重复，投递失败下次采样重试。监控重启会重置进程增量窗口。
- 快速止损执行 `release close --reason incident-编号`。关闭仅冻结新 Run，已发出的外部操作仍需核对。工具结果未知时先运行 pending 并核实下游回执，禁止自动重放。

## 5. 缩短更新窗口

1. 服务正常时完成源码和镜像摘要核对、依赖安装、构建、分发、隔离库升级演练、容量检查及回退准备。保留旧镜像和配置。禁止在生产库上试跑迁移。只调整容量使用 resize。
2. 确认部署节点和运行角色，暂停外部定时触发。先用 status 看在途任务、后台命令及工具租约，尽量选低峰。保持事件流、查询、取消和工具回调可达。只允许一个发布控制端。关闭准入后新 Run 会被拒绝，不能视作完全可用。
3. 对 004 升 005，先按下节停写并取得可恢复的数据库与工作区一致备份。在新镜像中执行 release migrate，再统一启动新版角色。005 只新建工具目录表，旧会话保留原目录，首次修改时写入新表。不要在混合版本下接流。
4. 用测试账号验证加载工具、下一轮调用、卸载、消息恢复及任务完成。核对当前 revision 和原准入范围再逐步放量。记录关闭准入、排空完成、停止入口、备份结束、迁移结束、入口健康、恢复新任务的时间。分别报告无法新建任务和入口不可访问的时长，不能用构建耗时估算停服时间。

## 6. 备份和回滚

本版要求 schema v4。已有 v3 环境必须按[升级和回滚步骤](../../docs/runtime-rollout.md#postgresql-v3-升级到-v4)停写、备份、迁移并统一切换所有角色，不能滚动混用两个版本。

1. 先关闭新增 Run 和定时触发，保留已有任务依赖的入口，等执行完成，在 Worker 仍在线时同步并回收所有工作区，确认无待核对副作用。运行 `release stop --reason maintenance`，脚本先关闭准入，确认排空后再停止入口和应用，保留数据库。默认最多等一小时，可用 --drain-timeout 60 将等待预算设为 60 秒（不含外部命令延迟）。超时不会停止服务，也不会自动恢复准入，先核实 status。额外 Worker 需在各自节点执行相同 Compose 参数的 `stop worker`。排空超时先人工核查，禁止直接删卷。
2. 运行 `release backup before-001` 和 `release verify before-001`。备份只允许无其他客户端的离线库，检查队列、工作区、恢复记录和灰度状态。记录数据库自定义归档、共享文件、镜像引用、校验和及完成标记。名称禁止复用。对象桶、外部工具和密钥分别备份。此流程为停写快照，需要低 RPO 时另配持续 WAL 归档与文件快照。
3. 在另一套隔离主机或全新存储环境使用原镜像摘要和密钥，独立项目、空卷、空目录、独立网络。执行 `release restore before-001`，再 `release start`、`release preflight`。核对运行终态、文件摘要、会话内容和解密。原集群及外部触发保持隔离，避免重复执行。恢复失败时保留现场，用另一套空目标重试。
4. 应用回退先冻结和排空。同一 schema 摘要可还原上一镜像和配置后 start。跨版本且没有新写入时切换到已经演练的还原集群。若灰度已经产生新写入，保留当前数据库和文件，使用兼容版本修复或回退，核对增量和外部副作用后再恢复路由。不得直接覆盖在线库或切回旧 SQLite。


## 单机日常更新

仅应用代码变更、依赖和配置不变、数据库结构完全相同、无不兼容数据写入时使用。发布期间只允许一个发布者，暂停其他开闸操作。多机、迁移、变更依赖或不兼容更新仍走维护流程。日常保留定期可恢复备份，快速切换不重复打包数据库和整个存储。

1. 在旧服务在线时核对版本、配置和依赖，保留原镜像及清单。在隔离副本演练更新与回退，实测耗时。复用有明确来源且依赖不变的镜像可运行下列命令。新清单从旧清单复制，只替换 runtime 的镜像 ID 和对应 configs.runtime（如有）。不修改旧清单。环境变量及端口沿用原值。
2. 执行预检，检查旧服务、容量、实际挂载的 Docker CLI 与沙箱镜像、候选 API 导入及数据库版本。切换前完成前端资源预置，保留旧资源，后端成功后再原子切换首页。
3. 去掉 --check-only 执行切换。有在途任务、后台作业、未决恢复或活跃工具租约时原子拒绝，旧服务继续接单。择低峰重试。成功后核对网关、业务验证及耗时。仅替换应用角色，连接可能重连，持续有任务的实例可能一直无法切换。没有零中断保证。

```sh
python ops/cluster/build.py "$NEW_TAG" --arch "$ARCH" --runtime-base "$OLD_RUNTIME_ID"
python ops/cluster/release.py --project "$PROJECT" --env-file "$ENV_FILE" --image-lock "$NEW_LOCK" refresh --previous-lock "$OLD_LOCK" --reason "compatible code update" --check-only
```

替换容器或探测阶段失败（含超时）时，工具先用独立容器查询原准入记录，确认关闸版本未被更改且无在途任务后，才尝试恢复旧角色。回退须通过镜像、心跳、容量与网关检查，才按版本恢复原准入。即使自动回退成功，发布命令也会返回失败。若查询失败、回退失败、关闸或开闸结果未知、进程中断或有并发操作，先查 status、实际镜像和任务，禁止盲目重启或强开。若准入关闭且确认无任务、无并发发布，按旧清单 start 和 preflight 后以当前版本恢复原租户、速率和上限。成功后需回退时交换清单，以相同流程操作。

### 兼容旧运行时

默认由目标镜像在一次性 API 容器内执行在线容量检查和空闲关闸。旧实例只需支持原有 rollout、worker 和关闸后的 preflight。回退到不支持 resize 或 idle_only 的版本时，交换清单后加 --controller previous，继续使用当前运行的新版镜像作控制器。先用 --check-only 检查两个镜像、控制器能力、实时容量和入口。任何检查失败都不要关流。仅限两版数据库结构和数据语义均兼容。

```sh
python ops/cluster/release.py --project "$PROJECT" --env-file "$ENV_FILE" --image-lock "$OLD_LOCK" refresh --previous-lock "$NEW_LOCK" --controller previous --reason "compatible rollback" --check-only
```

使用站点 seccomp 策略的部署必须在全局参数中指定 `--runtime-seccomp /absolute/path/profile.json`，放在 refresh 等子命令之前，沿用现场已审核的同一份文件。工具按原路径给应用四个角色叠加该策略，同时保留 no-new-privileges；不改数据库和入口。升级、回退和以后按锁启动均传同一参数。默认不覆盖 Docker 策略。不要重复在 Compose 覆盖层声明同一策略。核对现场原文件摘要和合并配置，缺少文件、策略不兼容或权限变化时停止发布。

首次升级时旧 monitor 可能不响应默认停止信号。确认空闲并关闸后，工具仅对无业务任务的 monitor 执行 stop -t 1，超时由 Docker 强制结束该监控进程。其他进程保留原停止策略。工具并行停止监控并替换三个应用角色，两个操作完成后再启动监控。监控进程首次采样前最多等 8 秒让 API 就绪，随后即使入口不可用也会启动正常告警。工具仍在同一轮关闸期间核实心跳、容量、入口、监控和内部端点隔离，最后以原版本号校验并恢复准入。API 容器健康探测间隔从 5 秒改为 2 秒。工具分段记录监控停止、应用拉起与通过校验的累计时间；实测时仍须独立连续采样入口与数据库准入状态，包含首次更新及逆向回退。快速路径限定单 Docker 宿主，容器启动时间与数据库心跳必须共用同一主机时钟。

RUNTIME_INIT 默认为 true。仅当 Docker 守护进程缺少 docker-init 时，在隔离环境的独立环境文件中设置 RUNTIME_INIT=false。确认合并配置中 api、worker、scheduler 和 monitor 四个角色的 init 均关闭。独立验证 PID 1 的退出、子进程回收、健康检查与回退耗时，生产使用同一设置。关闭后由应用处理信号和子进程，宿主恢复 init 支持后移除此配置并在下次更新时验证。既有容器的停机信号不会被新配置更改，若演练超时请保留线上版本。

迁移前在线运行 storage-audit 和检查未决恢复项，先处理不可读目录。历史 OverlayFS 的 work/work 须由宿主确认已卸载且仅为空占位后处理，禁止递归改权限、跳过备份错误或修改 upper。已生成的旧备份仍按随附权限清单恢复。
