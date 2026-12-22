# AetherCore 灰度发布手册

适用于独立 Linux amd64 灰度环境。先用独立租户和空库接入低风险会话。单机 SQLite 的原入口、端口和数据路径不变。旧会话整库迁移、工作区接管和真实负载验收见[运行手册](../../docs/runtime-rollout.md)。本目录覆盖一套 API、一个 Scheduler、一个或多个 Worker、一套 PostgreSQL 15、Nginx 和监控服务。数据库与入口各为单实例，首批灰度需要接受维护窗口和单点故障风险。若要求无停机或自动主库切换，需先在目标平台接入冗余入口及高可用数据库并重做恢复演练。

## 1. 构建和隔离验证

从仓库根目录执行。需要 Python 3.11+ 和 Docker Compose v2，验证环境使用 Docker Desktop Linux 容器。构建脚本只收集 Python 源码、SQL、内置技能文档及指定的运维文件，镜像基于固定摘要，Python 依赖锁定 Linux amd64 wheel 和 SHA-256。更新依赖时在可信构建机重新下载并审核完整 wheel 集，更新锁文件后重跑隔离测试。生产使用通过验证的同一镜像，归档发布版本和镜像摘要。

```bash
python ops/cluster/build.py aethercore-canary:verify --wheels .runtime/linux-wheels
python ops/cluster/verify.py --image aethercore-canary:verify
```

没有本地 wheel 时，可在联网构建机去掉 `--wheels .runtime/linux-wheels`。隔离验证只在随机 Compose 项目内执行，网络为 internal，不映射宿主端口，不挂 Docker socket。使用内置模拟模型和告警接收端。完成后清理两个测试项目及其临时卷。检查覆盖生产配置渲染、数据库初始化、HTTP 登录、会话、429、SSE 及回放、Worker 下线和恢复、告警投递、备份完整性、恢复后启动、拒绝覆盖非空库与损坏检测。独立的 Docker 沙箱专项测试见后端测试集。

## 2. 生产环境准备

1. 将经过验证的镜像存入受控仓库，使用 `仓库路径@sha256:摘要`。在专用机器上准备 Git 同版本的 ops 文件、Docker CLI、沙箱镜像和 Compose。按 [release.env.example](release.env.example) 把配置存到仓库外的 `/etc/aethercore/canary.env`，仅发布账号可读。使用干净发布进程，避免同名 shell 变量覆盖 env 文件。禁止记录完整 Compose 配置、容器环境和控制文件。
2. 为数据库管理员、应用数据库角色、登录签名、凭据加密、初始管理员分别生成随机密钥，建议每项 32 随机字节以上，数据库密码使用 URL 安全字符。恢复必须复用凭据加密密钥。迁移命令仅在新库创建管理员，改环境变量不会更新已有密码。初次登录后轮换管理员口令。示例库使用非超级用户的库所有者，网络不发布数据库端口。隔离接入层与管理权限。
3. `PUBLIC_URL` 使用无尾斜线的 HTTPS 来源，外部负载均衡器在宿主机终止 TLS，保持 SSE 无缓冲，空闲超时至少 90 秒。仅反代 `127.0.0.1:18100/api/v1/`，拒绝 internal 路径。外层按可信身份或租户整组路由，白名单外的用户在此拦截。应用灰度仅限制 Run 的准入，登录和工作台等其他写接口仍可访问。默认入口总限速 200 请求/秒，突发 128，上传上限 64 MiB。监控端口 `127.0.0.1:19100` 只供内网采集。均可通过 env 调整端口。
4. 所有节点在宿主和容器内都使用相同绝对路径 `/srv/aethercore/storage`。预建专用持久目录并授权 UID/GID 10001 读写，多节点要求共享文件系统支持原子重命名。内置技能随镜像只读发布。`BACKUP_DIR` 指向独立加密磁盘的绝对目录，授权 10001，禁止放在数据目录内。另存异地、不可变副本和密钥。仅从可信备份介质还原，校验和用于发现损坏。
5. `NODE_ID` 使用稳定且唯一的节点名。`DOCKER_GID` 取 Docker socket 的宿主组号。仅 Worker 挂载宿主 `/usr/bin/docker` 与 socket。此权限可控制整台宿主机，使用专属执行机，不与无关服务混部，沙箱内部禁止挂载 socket。沙箱固定使用 Docker，禁用本地回退和默认网络，真实工具放行前实测权限、挂载和文件同步。API、调度、监控容器无 Docker 权限。
6. 设置模型 HTTPS 地址、模型名称、密钥、全局并发、RPM、TPM 和每进程模型并发。使用上游费用硬限额并按账号汇总多个地址的额度。限制 Worker 出口到批准的服务。告警 URL 必须为 HTTPS，接受 JSON POST，配置值班通道并先测试触发和解除。真实模型费用和告警外发均需单独授权。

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

每次 open 前先关闭、等待排空并复查 status 的 revision。重复 `--allow` 可指定多个租户。带平台身份的工作台用户按 platform 计量，包含 standalone 平台；仅无平台会话使用 user。租户名单替换生效，空名单不能开启。控制记录在 runtime_rollout_history。应用拒绝时返回 429 和 Retry-After。全局令牌桶以每秒 rate 补充，最多积累一秒额度。并发上限统计准备中、排队、已领取和执行中的全部 Run，含子任务和恢复应答。降额不会终止存量任务，关闭期间新子任务与恢复应答也会被拒绝。取消、已存在的幂等结果和事件回放保留。

| 放量上限 | 建议最短观测时间 | 范围 |
| --- | --- | --- |
| 20 | 30 分钟 | 内部低风险测试租户 |
| 100 | 2 小时 | 少量白名单 |
| 300 | 6 小时 | 覆盖业务高峰 |
| 500 | 24 小时 | 跨清理周期 |
| 1000 | 48 小时 | 稳态和故障余量验证 |

按档人工审批，不自动加量。任一正确性事故立即 close 并在外层冻结相关写入口。延迟和失败率超标停止升级，确认恢复后再降档开放。预检不会替代值班人员核对观测时长、实际外部额度和业务结果。

### 额外执行节点

千路按每 Worker 默认 112 个主任务槽、70% 利用率、损失最大一个节点后仍有容量估算，至少 14 个 Worker。预检采用在线心跳上报的槽数。以单 API、14 个 Worker、一个 Scheduler、业务池 6 和当前控制池计算，含维护余量需要 210 个可用数据库连接。示例主库上限 240。预检输出模型并发上界，实际吞吐仍受 RPM、TPM、供应商与模型时长制约。

如已有私有 Docker Swarm，可在专用集群创建独立、可附加、加密的 overlay 网络，所有节点设置相同的 `CLUSTER_NETWORK` 和 `EXPECTED_WORKERS`，为每台机器单独设置稳定 NODE_ID。控制机在 release 函数的 `--project` 参数后、子命令前加入 `--distributed`。先在控制机 migrate，再在额外执行机上运行以下命令，最后在控制机 start。检查节点互通、网络隔离、同路径挂载、节点失联与恢复。远程节点只启动 worker，不在本地建立第二套数据库或调度器。

```bash
docker compose --env-file /etc/aethercore/canary.env -p aether-node02 \
  -f ops/cluster/compose.yaml -f ops/cluster/production.yaml -f ops/cluster/distributed.yaml \
  up -d --no-deps worker
```

## 4. 监控与告警

每 5 秒读取内部认证指标并检查 API 就绪。用现有采集系统抓取 `/metrics`，独立对采集失败、`aethercore_monitor_fresh != 1` 和 `/ready` 非 200 告警。进程自身中断时需要外部探活。另监测宿主资源、共享磁盘、PostgreSQL WAL 与备份年龄。控制 token 仅写入 API 和监控共享的专用卷。

- 5 分钟窗口检查交互准入 P95 200 ms、排队至启动 P95 1 s、事件持久化 P99 250 ms。按直方图阈值以上的样本比例判断。持久化完成与失败终态从数据库统计，失败或开放时拒绝比例超过 0.1% 触发。拒绝包含灰度外请求，需结合入口日志区分业务流量。
- Worker 缺失、就绪失败、最老排队超 5 秒、过期租约、工具结果未知、心跳异常、模型限流和结算异常均会告警。Webhook 字段为 service、firing、resolved，只发送规则名称。状态改变立即通知，持续故障 15 分钟重复，投递失败下次采样重试。监控重启会重置进程增量窗口。
- 快速止损执行 `release close --reason incident-编号`。关闭仅冻结新 Run，已发出的外部操作仍需核对。工具结果未知时先运行 pending 并核实下游回执，禁止自动重放。

## 5. 备份和回滚

1. 先从上游摘流，关闭新增 Run 和定时触发，等执行完成，在 Worker 仍在线时同步并回收所有工作区，确认无待核对副作用。运行 `release stop --reason maintenance`，脚本关闭准入、停止入口、等待最多一小时排空，再停应用，保留数据库。额外 Worker 需在各自节点执行相同 Compose 参数的 `stop worker`。排空超时先人工核查，禁止直接删卷。
2. 运行 `release backup before-001` 和 `release verify before-001`。备份只允许无其他客户端的离线库，检查队列、工作区、恢复记录和灰度状态。记录数据库自定义归档、共享文件、镜像引用、校验和及完成标记。名称禁止复用。对象桶、外部工具和密钥分别备份。此流程为停写快照，需要低 RPO 时另配持续 WAL 归档与文件快照。
3. 在另一套隔离主机或全新存储环境使用原镜像摘要和密钥，独立项目、空卷、空目录、独立网络。执行 `release restore before-001`，再 `release start`、`release preflight`。核对运行终态、文件摘要、会话内容和解密。原集群及外部触发保持隔离，避免重复执行。恢复失败时保留现场，用另一套空目标重试。
4. 应用回退先冻结和排空。同一 schema 摘要可还原上一镜像和配置后 start。跨版本且没有新写入时切换到已经演练的还原集群。若灰度已经产生新写入，保留当前数据库和文件，使用兼容版本修复或回退，核对增量和外部副作用后再恢复路由。不得直接覆盖在线库或切回旧 SQLite。
