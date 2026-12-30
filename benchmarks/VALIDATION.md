# 从原题到优化决策

## 三方横评的覆盖范围

三方采用相同的 16 函数协议，合并 direct 的 8 题与 test32 的 32 题，核验编号并集与上游 test 完全一致。新增 32 题使用 9 个并发槽，19 个网络异常题整组补跑一次，分两批使用 5 和 3 个并发槽。首批 8 题与后续 32 题在不同时间段执行，网络负载不同，不用这两批比较速度。新增记录含 2,046 次请求尝试。下文的 6,623 次及 8 题抽样说明只对应初始实验。

三方完整配对 28 题。第 100 题发生客户端超时，其余 11 题存在未恢复的传输故障。未取得判分记缺失。通过率仅使用完整配对，缺失可能造成选择偏差。问答轮数按模拟用户调用数减去终止轮计算，逐场核对总步骤数等于用户调用与工具次数之和的两倍。统计排除初始问候和终止信号。单次输入峰值取客户端请求中的最大输入 Token 数。

[离线图形报告](results/index.html) · [前期实验与协议](METHOD.md) · [安装三方客户端](README.md)

本次新增实验文件记录 6,623 次请求，含无效首批和补跑，未重复累计 matrix_checked 里复制的旧行。另有模型名探测、协议排查和 24 号题的三路试跑。渠道计费与缓存折扣未知，无法据此精确推算额度。114 题全量对照，原版 98/114，组合版 94/114。7 题由失败变通过，11 题由通过变失败。通过率差为 −3.5 个百分点，配对区间 −10.5 至 +3.5。仅看 test 为 33/40 和 35/40。组合版数据库未达标从 10 增至 17 次，语言断言失败从 8 降至 5 次，两个原因可能同时出现。每场 Agent 平均输入与输出合计从 130,130 增至 157,939 tokens。建议保留原版默认配置。

## 先看证据边界

- 本次没有新增自编业务题。公开主实验用 [τ² 官方源码](https://github.com/sierra-research/tau2-bench/tree/9daa383b5fe51615248e320759c86a9e100ba5fa) 的英文零售原题、政策、工具、模拟用户、编排和评估器。114 个任务编号对应 74 道训练题和 40 道测试题。重复客户意图和相近业务规则会造成相关性，不能等同于 114 个互相独立的业务领域。
- 三方对比从官方 test 列表用 Python 3.13 的 `random.Random(1222).sample(test, 8)` 抽样。AetherCore 的全量版本实验单列，不能给另外两家填 114 题的成绩。原先 22 道自编和 2 道改编题只用来定位回归、检验模型变化和消融。以前的 Terminal-Bench 单题仍在[试点](results/pilot.html)里。
- [τ² 判分文档](https://github.com/sierra-research/tau2-bench/blob/9daa383b5fe51615248e320759c86a9e100ba5fa/docs/evaluation.md)允许不同路径达到等价结果。该快照有 112 题使用数据库状态与自然语言断言，另 2 题只看数据库。运行时选用上游可配置的 substring 通信检查，这 114 题均无单独的 COMMUNICATE 奖励项。保留官方奖励规则，无本地逐字匹配。遵循 [Anthropic 的 Agent 评测实践](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) 区分工具轨迹和最终状态。
- 这是定制模型与传输条件下的官方任务实验。用户、Agent 和自然语言裁判共用 deepseek-v4-1-flash-261214，避免跨渠道传输。上游 generate 的 completion 被替换为 Responses 传输，未复用其默认模型、定价、采样或种子。每次模型请求上限 2048 输出 token，关闭思考。抽题和调度种子可复现，模型输出不可保证复现，模拟用户也会随 Agent 的回答改变。不能视作官方排行榜分数。
- 历史业务题保留严格交付要求。另以状态、操作安全和答案末行做事后复核，兼容解释、全半角、逗号空格和顿号。截断记录不猜后文，文件移动依赖原验证器。这个复核不能覆盖所有自然语言变体，不能用来回写首次成绩。不要把两个口径混合成一个排行榜。

## 两种不同的对照

**客户端对照**每个任务开启新进程，限制业务访问为隔离宿主。三方分别运行真实 AetherCore c7623ab、Claude Code 2.0.72 和 DeepSeek Harness 0.3.0-rc.4。单工具协议要求显式通过 operate 发送顾客消息和函数 JSON。13/24 场提前退出，只有 11 场取得判分，没有三方均完成的共同题。报告保留所有尝试，不将无判分解读为数据库失败。

16 函数协议在模型边界展示官方工具，把文本自动发给顾客，函数调用映射回各自的宿主入口，收到顾客回复后再继续。工具调用与文本共存时优先执行调用。模拟器终止后返回本地结束标记，不参与判分。该模式同时改变工具声明和对话转发，不能把全部差值归因于工具扁平化。每场限制客户端 26 次推理，用户与判分另限 26 次。直接协议的 49、60、86 发生网络或消息异常，各整组重跑一次。未重跑有效失败。两种模式各自只计一轮，时间段和并发不同。

**AetherCore 版本对照**使用常驻服务和独立会话，按任务成对打乱顺序。每场 40 次请求包含用户与判分。官方 16 项工具由隔离的异步代理交还上游工具环境执行，不触达本地业务服务。原版与组合版都在提示中附官方政策和函数清单。组合版还把清单放入模型原生函数声明，改变第 5 条回复规则。工具参数转回 call_tool 进入同一 Agent 循环。重复声明的额外输入开销包含在数据中。这个实验不能单独辨识是规则、声明还是冗余上下文改变了分数。21、64、81 发生网络故障，已整组重跑。所有修复均保留独立原文件，decision.py 拒绝仅替换单边或重复替换同一题。

每个版本的 114 场只按题编号配对。95% 区间使用 10,000 次配对 bootstrap。题目相关性、裁判偏差和单题采样不确定性仍存在。报告另列 40 题 test 子集。分类以官方参考动作归类，参考动作不作为选手判分条件。

## 旧题消融与建议

- 24 题两轮，原始 35/48，单改回复规则、单改直接声明、精简系统提示各 39/48，组合 46/48。原版的第 5 条规定解释工作、产物、风险，与仅输出值的任务冲突。只改这条后，按结果复核仅多通过 1 次。只改工具声明后，违规写入尝试从 7 降至 2。
- 独立第二批重复同样题目，原版 37/48，组合 42/48，删除运行时附加状态 37/48。第一批移除附加状态时错误假设其位置固定，整臂 48 次作废，源文件中可见 invalid_payload。两批组合结果严格分 72 → 88，复核 77 → 89。按 12 个题族聚类，严格分增量区间约 +6.3 到 +27.1 个百分点。多方案探索、事后选取和重复题目使该估计偏乐观，优先参考公开题。
- 旧面板 Qwen3.8 Flash 使用相同网关和三家进程，仅跑一轮。首批辅助请求偶有模型在未声明工具时生成额外调用，原适配器中止整题。修复后只在没有工具且另有正常文字时丢弃这些调用，并记录计数，不执行任何额外工具。完整重跑后，manifest、join 各整组重跑一次。耗尽请求上限保留失败。
- 不建议全局替换工具协议。优先实现格式指令例外、基于当前授权的只读策略、用户改口时作废旧确认。小集合采用直接声明时保留校验与授权，不重复把全部 schema 写入系统消息。下轮用同样的公开题分别隔离回复规则、工具声明、清单去重与写前确认，每组多次采样，并用独立裁判复核自然语言分歧。两种 CLI 的 8 题差异不足以确定总体排名。
- 冷启动探针用固定决策驱动真实客户端，通过同一条读取路径测 6 个进程，预热指标是进程内后三次读取往返，不能等同于热服务的完整任务延迟。工具发现、跨会话、记忆、上下文压缩、子 Agent 的 61 个现有项目测试用于功能回归，未被当成外部系统的能力积分。本次没有覆盖这些特性的跨平台端到端对照，未修改线上默认值。

## 复跑

离线报告按本批实验冻结。图表读取 JSONL，解读文案只适用于本批证据。保留原始文件，更换数据集时同步复核叙述。无需服务器或密钥。

```powershell
python -X utf8 benchmarks/decision.py
python -m pytest -q benchmarks backend/tests/test_eval_fixtures.py
```

真实运行从仓库根目录开始。先按 README 和 METHOD 准备原有客户端、固定后端快照与公开资产。仅在本地设置 BENCH_KEY_FILE 和 BENCH_ENDPOINT，分别指向密钥文件与已确认的 HTTPS Responses 地址。不要将值提交到仓库。新命令要求输出文件不存在。

```powershell
$env:BENCH_BACKEND=(Resolve-Path .runtime/frozen-c7623ab/backend).Path
$env:BENCH_PYTHON=(Get-Command python).Source
$env:TAU2_DATA_DIR=(Resolve-Path .runtime/bench-tau2/data).Path
git -C .runtime/bench-tau2 sparse-checkout add src/tau2 data/tau2/multilingual/en
python -m venv .runtime/tau-env
.runtime/tau-env/Scripts/python.exe -m pip install -e .runtime/bench-tau2 audioop-lts
$gateway=@("--key-file",$env:BENCH_KEY_FILE,"--endpoint",$env:BENCH_ENDPOINT)
$ids=@("101","86","70","5","60","108","55","49")
.runtime/tau-env/Scripts/python.exe benchmarks/retail.py @gateway --workers 14 --budget 5400 --limit 40 --out .runtime/retail.jsonl
.runtime/tau-env/Scripts/python.exe benchmarks/retail.py @gateway --agents aether claude dsh --workers 5 --budget 1080 --limit 26 --ids @ids --direct --out .runtime/direct.jsonl
.runtime/tau-env/Scripts/python.exe benchmarks/retail.py @gateway --agents aether claude dsh --workers 3 --budget 1080 --limit 26 --ids @ids --out .runtime/clients.jsonl
python benchmarks/retail_groups.py
python benchmarks/ablate.py @gateway --workers 12 --repeats 2 --out .runtime/factors.jsonl
python benchmarks/ablate.py @gateway --workers 8 --arms base tail both --repeats 2 --out .runtime/confirm.jsonl
python benchmarks/ablate.py @gateway --suite clarity --arms base --repeats 12 --out .runtime/clarity.jsonl
python benchmarks/study.py @gateway --model qwen3.8-flash --budget 504 --repeats 1 --out .runtime/matrix.jsonl
python benchmarks/recover.py .runtime/matrix.jsonl @gateway --include-protocol --out .runtime/matrix_checked.jsonl
python benchmarks/startup.py --out .runtime/startup.jsonl
```

只在发生传输或协议错误时对相应整组追加一次复跑。零售使用相同命令和 --ids 指定故障题号，另存为 *_retry.jsonl。没有重跑请求耗尽或自然失败。原始三方和版本对照的请求上限分别按进程和对话计算，组合运行本身会产生真实用量。
