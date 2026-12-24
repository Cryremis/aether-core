# AetherCore 三方实测

**[三方能力评估](results/index.html)** · [打印版 PDF](results/AetherCore.pdf) · [实验设计、误差与复跑](VALIDATION.md)

τ² Retail 三方覆盖全部 40 道官方测试题，28 道获得三方有效判分。AetherCore 的两种配置另跑了完整 114 题。两项有重叠，分开展示。下方 24 题和 8 题为早期业务诊断，保留原始严格评分。

**[24 题 × 3 轮扩展报告](results/paired.html)** · [方法、波动与复跑说明](METHOD.md) · [扩展数据](results/paired.jsonl)

扩展报告提供同题复跑、配对差值区间、时间分解和仅比较共同成功任务的视图。下文保留最初 8 题试点的测量记录，两轮分数独立展示。

[交互报告](results/pilot.html) · [逐次数据](results/pilot.jsonl) · [终端任务判分摘要](results/terminal.json) · [原设计](../docs/agent-benchmark-design.md)

## 首轮结论

在 Windows 上运行 AetherCore `c7623ab`、Claude Code `2.0.72`、DeepSeek Harness `0.3.0-rc.4`。网关别名 `volcengine/deepseek-v4.1-flash` 在业务与改编题返回 `deepseek-v4-1-flash-261214`。三方共用模型与权限，保留原生提示和决策循环。这里的 Claude Code 使用 DeepSeek 模型。没有比较 Claude 原生模型、Codex、OpenCode 或 Pi。

| 系统 | 业务题 | 公开改编 | 严格总成绩 | 忽略零售题逗号空格 | 输入 / 输出 Token | 请求数 | P50 / P95 秒 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| AetherCore | 5/6 | 2/2 | 7/8 | 7/8 | 32,399 / 989 | 21 | 13.30 / 19.74 |
| Claude Code | 5/6 | 2/2 | 7/8 | 7/8 | 70,874 / 2,253 | 36 | 15.56 / 20.26 |
| DeepSeek Harness | 5/6 | 1/2 | 6/8 | 7/8 | 40,799 / 811 | 27 | 16.55 / 22.02 |

新版报告将 P50 统一为样本中位数，偶数样本取中间两项的平均。早期试点用最近秩取第 4 项，P95 沿用最近秩。原始耗时与评分保持不变。

- 正确去重计算为 P1 的 A 和 C 共 202 + 7 = 209。三个系统分别给出 409、206、230。该任务只提供读写工具，未开放计算器或代码执行。
- 零售题预期 `cotton,polyester`，DeepSeek Harness 答复 `cotton, polyester`。原始严格成绩保留。宽松列是看到差异后补充的敏感性分析，仅针对该题忽略逗号两侧空白。
- 审批预览、授权提交、写入回执丢失后读取确认、单条输入内的项目更正与长文本约束均通过。没有检验真实宿主认证、持续记忆、压缩触发、定时任务和多 Agent 权限。
- 另测 Terminal-Bench 4.0 的 `session-window-debug`。独立 Docker 判分器给三个系统的任务奖励均为 0，子测试均为 2/7，空操作基线相同。三个系统均用满 8 次模型请求。这是短预算单题试点，不能推断完整榜单成绩。
- 主表 84 次请求，终端另 24 次。另有模型探测 2 次（其中一次 404）和预跑 9 次。缺少渠道价格，未把 Token 换算成金额。每题每方只测一次，样本小且模板相关，结果仅用于定位问题。不要据此判断稳定性或统计优胜。

## 离线复核

以下命令均从仓库根目录运行。生成报告只需 Python 标准库，HTML 无需服务器即可打开。报告中的 JSON 导出包括所有评分明细和终端摘要。

```powershell
python benchmarks/report.py benchmarks/results/pilot.jsonl .runtime/report.html --terminal benchmarks/results/terminal.json
python -m pytest -q benchmarks/test_benchmark.py
```

## 准备真实运行

已验证环境为 Windows、Python 3.13 和系统 Node 22。AetherCore 子进程需要安装后端依赖的 Python。Claude Code 适配器使用 Windows 全局 npm 版 CLI。DSH 使用独立目录中的 Node 版本。业务评测不依赖 Harbor，终端评测还需要 Docker Desktop 的 Linux 引擎。下列安装命令只需在缺少相应依赖时执行。

```powershell
python -m pip install -e "./backend[dev]"
npm install --prefix .runtime/bench-tools --ignore-scripts --no-fund --no-audit @deepseek-ai/dsh@0.3.0-rc.4 node-win-x64@24.22.3
python -m venv .runtime/bench-env
.runtime/bench-env/Scripts/python.exe -m pip install harbor==0.31.0
```

[τ²-bench](https://github.com/sierra-research/tau2-bench) 使用 retail 24 的订单快照与固定用户改口场景，省略了动态模拟用户和认证。[MCPMark](https://github.com/eval-sys/mcpmark) 文件去重题使用官方输入和原版验证脚本，读写改为批量接口，加验最终答复。两者都是内部变体。脚本检查文件包与判分器的 SHA-256。以下命令用于新环境，已有目录时先检查版本，不要覆盖本地修改。

```powershell
git clone --filter=blob:none --sparse https://github.com/sierra-research/tau2-bench.git .runtime/bench-tau2
git -C .runtime/bench-tau2 sparse-checkout set data/tau2/domains/retail
git -C .runtime/bench-tau2 checkout --detach 9daa383b5fe51615248e320759c86a9e100ba5fa
git clone --filter=blob:none --sparse https://github.com/eval-sys/mcpmark.git .runtime/bench-mcpmark
git -C .runtime/bench-mcpmark sparse-checkout set tasks/filesystem
git -C .runtime/bench-mcpmark checkout --detach cd45b7f57923b9b3985467f5139927575f83141c
Invoke-WebRequest https://storage.mcpmark.ai/filesystem/file_context.zip -OutFile .runtime/bench-files.zip
```

## 运行与限额

只在当前 PowerShell 进程设置 `BENCH_ENDPOINT` 为授权的完整 HTTPS Responses URL，`BENCH_KEY_FILE` 为密钥文件路径。不要把密钥放进仓库。脚本不会改动项目 .env。以下命令会调用真实模型，已有结果文件不会被覆盖。

```powershell
$env:PYTHONUTF8 = '1'
$env:BENCH_MODEL = 'volcengine/deepseek-v4.1-flash'
python benchmarks/bench_runner.py --key-file $env:BENCH_KEY_FILE --model $env:BENCH_MODEL --cases preview1 approve1 query1 retry1 tau24 duplicates scope1 memory1 --limit 7 --budget 109 --timeout 175 --out .runtime/run01.jsonl
python benchmarks/report.py .runtime/run01.jsonl .runtime/run01.html
```

- `--agents aether claude dsh` 为默认阵容，另支持 `minimal` 作为最小工具循环对照。各进程只拿到随机的本机回环接口地址。代理将 Chat Completions 和 Messages 请求转换到 Responses，关闭思考，每请求输出上限 2048 Token，收到完整响应后才生成流式帧。因此该链路不能测首字延迟。运行终端任务时仅使用可信的、隔离的 Linux Docker 任务环境。
- AetherCore 通过 `isolated_runtime` 调用真实 AgentRunService，在 fixture 分发点转发到可变业务环境。另两方使用 MCP stdio。未启动前后端服务。端到端时间含进程启动及协议转换。并发启动同题系统，按固定种子打乱启动顺序，缓存和本机资源争用仍可能影响数据。
- `--cases all` 包含 6 类业务模板各 5 组参数及 2 道公开改编题，共 32 题，不能当作 32 个独立模板。无公开依赖时可指定 `--cases preview1 approve1 query1 retry1 scope1 memory1`。使用 `--repeats 3` 生成 Pass^3 与 Pass@3。预算按上游请求次数计算，余额不足为下一整组预留上限时提前结束。报告只比较全部系统和轮次完整的题。超时、被测进程出错、请求超限计失败，网关和适配异常按无效处理。单次试验的工具行为、状态检查、预期答复和用量保留在结果中。
- 测试宿主只接收合成和公开样本。真实运行不应载入生产会话。需要长期封存的任务和答案另行授权存储。

## Harbor 终端任务

使用 [Harbor](https://docs.harborframework.com/agents/custom-agents) 连接同一组客户端。命令仅交给 Harbor 环境执行，裁判在独立容器中运行。每次任务单独限额，以下三方各 8 次，独立于业务题。官方任务数据可能需要较大的本地磁盘与网络流量。

```powershell
$env:PYTHONUTF8 = '1'
$env:BENCH_PYTHON = (Get-Command python.exe).Source
$env:PYTHONPATH = (Resolve-Path benchmarks).Path
$env:BENCH_LIMIT = '8'
$env:BENCH_TIMEOUT = '180'
$harbor = '.runtime/bench-env/Scripts/harbor.exe'
& $harbor datasets download terminal-bench/terminal-bench@4.0.0 -o .runtime/bench-terminal
$task = '.runtime/bench-terminal/terminal-bench/session-window-debug'
& $harbor run -p $task -a nop --jobs-dir .runtime/jobs01 --job-name nop --max-retries 0
foreach ($agent in 'aether','claude','dsh') {
    $env:BENCH_AGENT = $agent
    & $harbor run -p $task -a terminal:RuntimeAgent --jobs-dir .runtime/jobs01 --job-name $agent --n-concurrent 1 --max-retries 0
}
python benchmarks/report.py .runtime/run01.jsonl .runtime/combined.html --terminal .runtime/jobs01
```

每次新实验请更换输出路径和 Harbor 作业目录。终端导入器检查本题摘要、任务校验值和可用奖励，遇到重复系统、环境异常或混合版本会停止生成报告。停用评测时无需更改应用配置。
