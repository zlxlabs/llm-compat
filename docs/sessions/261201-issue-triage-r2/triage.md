# 2026-12-01 缺陷 issue 分诊第二轮（遗留收口 + 主动深审）

- 仓：`zlxlabs/llm-compat`
- 主脑会话：Claude Code「小仓合集 6」分诊会话（开场简报 triage-batch7-261201/brief-small-repos-6.md）
- 基线：`origin/main` = `f8f9595999b1ada10a8874c12857582c5c50bf81`
- 范围：open 且带 `bug` 或 `类型:缺陷` 标签的 issue（开工与每批派卡前重拉）；本轮新增主动深审发现。

## 1. 范围与逐条核实

- 范围（12-01 07:3x UTC 拉取）：`bug` = #63 #65 #68（上一轮终审转出的 P2 遗留，本轮按缺陷纳入修复）；`类型:缺陷` 无。#40 为门禁调用方问题，非 bug 标签，不在范围。
- 核实：只读卡 V-LC（`dlg-20261201-074047-9f57f1`，codex-pi-sol）在主干 `f8f9595` 用公开 API + 本地 HTTP 服务器实测，报告 `~/.local/state/delegate/20261201-074106-big-codex-pi-sol-llm-compat/report.md`（附可重放探针）。

| issue | 结论 | 当前主干位置 | 证据摘录 |
|---|---|---|---|
| #63 | 仍成立 | `src/llm_compat/_keyword_cache.py:68–77` | 200 后 `(['audit-keyword-63'], 1)` → 晚到 503 后 `([], 1)`，同输入改发主模型 |
| #65 | 仍成立 | `client.py:137–145,162–174`、`retry.py:79–97` | 预算 0.5s，第二次 POST 在 +0.830s 抵达，调用仍成功（838ms） |
| #68 | 仍成立 | `client.py:37–44,69–77,308` | 创建流→close→重建后首次迭代 `RuntimeError: client has been closed`，服务端未收到请求 |

无可关闭项。

## 2. 根因归并

| 组 | 覆盖 | 根因 | 为何反复出现 | 根治 | 只修症状会漏 |
|---|---|---|---|---|---|
| R1 等待点前的快照在等待点后直接使用 | #63 #65 #68 | 阻塞回源 / 信号量排队 / 延后首次消费前取得的判断或资源，等待之后不复核就使用 | 异步/多线程代码把「检查」和「使用」写在等待点两侧，测试只覆盖无竞争的顺序路径 | 在使用点复核：词表回源后锁内复核且失败不覆盖已有条目；取得信号量后、POST 前复核同一期限；流在首次 `__anext__` 才取当前 HTTP 客户端；每条配时序/并发回归测试 | 同文件其他等待点（如降级链切换、轮询线程刷新）仍按旧模式；卡内只修三处，深审 DA-LC-1/2 另查同形态点 |

## 3. 顾问意见与裁决

双顾问同一载荷（五仓合并，`~/.local/state/delegate/drafts/triage-batch7-261201/sr6/consult-payload.md`）。报告：Codex astra `~/.local/state/agent-config/consult/20261201-170241-codex-astra-09e2bb/report.md`；CC fable5 `~/.local/state/agent-config/consult/20261201-170204-claude-fable-09e2bb/report.md`。

| 点 | astra | fable5 | 裁决 | 理由 |
|---|---|---|---|---|
| R1 归并 #63/#65/#68 | 同意归并，#68 反对「用前复核」作根治（需覆盖整次流读取） | 部分反对：三种修法；#63 另有回源失败 fail-open 根 | **采纳为验收项**：LC-1 卡在途不拆；终审卡 R-LC-70 第 1、3 条专查单线程冷启动失败是否放行、流读取中途客户端被关的窗口 | 归并作审查线索成立；两家共同点是验收要覆盖兄弟洞 |
| #71 判据 | 限于承诺返回正文的调用；null/"" 回调零次 | 「可交付产物」而非正文非空；工具调用 null 正文合法；覆盖异步/流式 | **采纳**：LC-71 卡本就限「无 tool_calls 且严格空」，同步异步两客户端各测 | 两家一致 |
| F07 403 blocked 误判 | 暂列 P2，看调用方约束 | 并入 LC-71（同属判错、相邻文件） | **采纳 fable5**：并入 LC-71（加 `errors.py`） | 后果是鉴权故障被掩盖并静默换模型，满足静默出错；顺手成本低 |
| F03 流式绕过 pre_request | 看调用方 | 若敏感词路由挂在 pre_request 则升 P1 | **驳回升级**：主脑核实 `_base.py:186` 签名 `pre_request: Callable[[str], bool]` 只收模型名，是熔断钩子不是敏感词路由 | 前提不成立 |
| F01 SSE `data:` 无空格 | 取得真实样本应按静默错误重判 | 升级，兼容库本职 | **驳回升级，保 P2**，汇总单写明触发条件与重判条件 | 无真实上游样本；两问第一问不过 |
| F02 n=2 串线 | 同上 | 入口拒绝 n>1 流式 | **P2**，汇总单记 fable5 的「不可达化」建议 |  |
| 分批 | LC-1、LC-71 无产物依赖 | LC-71 优先出队 | **采纳**：LC-71 首个补位 | 两家一致 |

## 4. 分批计划与落地进度

单卡（三处文件不交叉但同根因、同一回归测试风格，拆卡收益小于成本）：

| 批 | 卡 | issue | 范围 | 依赖 | 验收判据 | 状态 |
|---|---|---|---|---|---|---|
| 1 | LC-1 | #63 #65 #68 | `_keyword_cache.py`、`client.py`、`retry.py` + 对应测试 | 无 | 三条回归测试 base 红/修后绿；`uv run pytest -q` 全绿；`test_stream_terminal.py` 引用环测试保持绿 | **已合并** PR #70；原生 Codex 终审通过；#63/#65/#68 带证据关闭 |
| 2 | LC-71 / 71b | #71（含 F07 403） | `_base.py`、`errors.py` + 同步/异步测试 | 无 | 空正文按降级链处理，403 非内容过滤不误判 | **已合并** PR #72/#73 `9822b7a8`；主脑红验 2 failed→all pass + 2322 passed；#71 带证据关闭 |
| 3 | LC-74 / b / c / d | #74 | `src/llm_compat/client.py`、`tests/test_stream_post_terminal_heartbeat.py` | 无 | `finish_reason` 后持续 `: ping` 不永久挂起；Py3.11 `asyncio.timeout` 取消传播不吞 `CancelledError` | **已合并** PR #75 `b422fea113f8bf841689e39a7f46c300742c2876`；`R-LC-75c`（kimi-pi）通过（0 P1 / 0 P2，2335 passed）；#74 带证据关闭 |

## 5. 主动深审

| 卡 | 模块 | 执行器 | 状态 | 发现 |
|---|---|---|---|---|
| DA-LC-1 | 调用主链（_base/client/sync/retry/errors/fallback/_trace/_types/_messages/_compat/json_utils） | codex-pi-sol（dlg-20261201-080242-2b925b） | 完成 | 执行器报 7×P1 + 1×P2，主脑按 personal 两问复核：F04 定 P1 → #71（F07 采纳顾问意见并入 #71）；其余降 P2 → 汇总单 #76 |
| DA-LC-2 | 检测/能力表/collector/scripts | codex-pi-sol | 完成 | F01–F03 降 P2 + A01 P2 → 汇总单 #76 |
| DA2-LC-1 | 二轮流式路径 | codex-pi-sol | 完成 | F03 定 P1 → #74；F01/F02/A01 P2 → 汇总单 #76 |

DA-LC-1 逐条复核（报告 `~/.local/state/delegate/20261201-080255-big-codex-pi-sol-llm-compat/report.md`，执行器均已实跑探针）：

| 编号 | 执行器定级 | 主脑定级 | 理由（两问：真实使用会触发吗 / 后果可接受吗） | 去向 |
|---|---|---|---|---|
| F04 空正文记成功 | P1 | **P1** | 上游偶发空正文是真实场景；调用方落盘空摘要且无任何失败信号 | #71 |
| F01 `data:` 无空格 SSE 行被丢 | P1 | P2 | 现用网关均输出 `data: `，无证据会混用两种分隔；规范合法，值得修 | 汇总单 |
| F02 `n=2` 流式串线 | P1 | P2 | 已知消费方无 `n>1` 流式调用 | 汇总单 |
| F03 流式绕过 `pre_request` 熔断 | P1 | P2 | 后果是多发请求/费用，结果正确，非数据错 | 汇总单 |
| F05 JSON `NaN` 被接受 | P1 | P2 | 模型输出 NaN 罕见；下游序列化会显式报错而非静默 | 汇总单 |
| F06 在途读取不受总超时约束 | P1 | P2 | 结果正确只是超时；无限挂起需上游持续保活且永不结束，未见实例 | 汇总单 |
| F07 403 含 `blocked` 误判内容拒答 | P1 | P2 | 仍返回配置的备选模型答案，权限故障被掩盖但非数据错 | 汇总单 |
| A01 `prescan_skips` 多记 | P2 | P2 | 仅统计口径 | 汇总单 |

## 6. 打回明细

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| LC-71b | #73 | — | 主脑验收（未再派终审） | — | 范围限于原终审两项；主脑红验：head 换回 PR #72 版 `_base.py` 得 `2 failed, 11 passed`，head 全量 `2322 passed`；合并 `9822b7a8` | 通过 |
| LC-1 | #70 | 1 | Codex 终审（原生 codex，报告 `~/.local/state/delegate/20261201-093206-big-codex-llm-compat/report.md`） | 语义：测试设计 | 重试回归测试依赖约 1 秒真实调度窗口，高负载下随机失败；三处修复本身通过 | resume（codex-pi-sol 第 1 轮，改事件同步 + 受控时钟） |
| LC-71 | #72 | 1 | Codex 终审（原生 codex，报告 `~/.local/state/delegate/20261201-105307-big-codex-llm-compat/report.md`） | 语义：契约 + 测试设计 | 有降级链时 `""` 空正文直接报错不走降级（违反卡面锁定）；403 测试未断言实际请求次数；删除 blocked 经核无真实样本受影响 | resume（ocgo-muse-pi 第 1 轮） |

## 7. 执行器路由偏差记录

| 时间(UTC) | 卡 | 被拒腿 | 拒派原文 | 退回 |
|---|---|---|---|---|
| 12-02 02:10 | 终审 R-LC-75c | 原生 codex / cursor-pi | 原生 codex 在 Py3.11 跑过 19 passed 后触发 OpenAI `cyber_policy` 拒答；改派 cursor-pi 触发 `windows_untrusted` 阻断 | 退回 `kimi-pi`（不降级至 grok/glm）完成第 3 轮正式终审并通过 |
| 12-01 ~11:5x | LC-71 返修 | delegate resume | 盯守通知：archive 锁被 resume 无界读拖死（#8627），排队 resume 进程被停，P0 修复前禁用 resume | 停掉本会话排队中的 resume，改写接续卡 LC-71b（base PR #72 head `22387e11`）显式 codex-pi-sol 新派 |
| 12-01 09:0x | 终审 R-LC-70 | codex-pi-sol / codex-pi / 原生 codex | 全腿 `gated_7d`；原生 codex 不支持 readonly 档 | 临时改派 kimi-pi 只读（12-01 ~10:30 请求中止 `Request aborted`、无报告）；盯守放开额度后改派原生 codex default 档 + 卡面禁止改仓，作正式终审 |

## 8. 待用户批准

1. **手工发布 / 升级下游消费方版本**：本仓为 `personal` 档手工部署/发包库，本轮全部修复（PR #70/#72/#73/#75）已合入 `main`（最新 head `b422fea113f8bf841689e39a7f46c300742c2876`）。是否打新 tag / 发布并升级各消费方依赖版本，待用户拍板。

## 9. 流程摩擦记录

1. **OpenAI `cyber_policy` 误杀正常代码审查**：`R-LC-75c` 在原生 `codex` 上已独立跑通 Python 3.11.15（19 passed），在落盘报告阶段被上游安全过滤误杀；改派 `cursor-pi` 又遇 `windows_untrusted` 门控，最终由 `kimi-pi` 完整实跑通过。
2. **gate 主审对 Python 3.10 兼容性的反复误报**：PR #75 因 `asyncio.timeout` 多次被门禁主审质疑 Python 3.10 兼容性（尽管 `pyproject.toml` 声明 `requires-python = ">=3.11"`），最终加 `sys.version_info >= (3, 11)` 守卫与 `# noqa` 注释化解。
3. **merge-lease 远程记账 SSH 超时**：合并 PR #75 后 `--record-merge` 遇到 `ls-remote` 30s 超时（`merge left intact`），主干合并与关单不受影响。

## 10. 收尾核对

- **Open 缺陷核对**（2026-12-02 02:23 UTC 确认 `gh issue list -R zlxlabs/llm-compat --state open --label bug` 与 `--label 类型:缺陷`）：**0 条**（`[]`），与本分诊文档差集为空。
- **P2 改进汇总单**：已创建 `zlxlabs/llm-compat#76`（`enhancement` 标签），收录 `DA-LC-1`、`DA-LC-2`、`DA2-LC-1`、PR #70 与 PR #75 全部 P2/P3 遗留项（不含任何 P1）。
- **主干最新状态**：`main` = `b422fea113f8bf841689e39a7f46c300742c2876`，本轮 PR #70/#72/#73/#75 全部合入，缺陷 issue #63/#65/#68/#71/#74 全部带证据关闭。

### DA-LC-2 逐条复核（检测、能力表、Collector；报告 `~/.local/state/delegate/20261201-083510-big-codex-pi-sol-llm-compat/report.md`）

| 编号 | 执行器 | 主脑 | 理由 | 去向 |
|---|---|---|---|---|
| F01 预加载后 fork 的 worker 继承「轮询已启动」标记，词表永不刷新 | P1 | P2 | 需「先构造客户端再 fork」的预加载进程模型；已知消费方（AIP 等）为单进程 asyncio，无该部署形态 | 汇总单；注明一旦出现 gunicorn preload 等消费方即重判 |
| F02 probe_caps 把内容过滤的 200 当成「已证明关闭思考」 | P1 | P2 | 开发期探针脚本，输出为人工审阅后粘贴的候选片段，不直接进生产 | 汇总单 |
| F03 早期源码部署的 Collector 旧卷升级后 /stats 与写接口 500 | P1 | P2 | 需从 338a6b7 时期源码部署且保留旧卷；500 为显式失败；无证据存在该形态的在用实例 | 汇总单；注明若在用实例 /stats 返回 500 即重判 |
| A01 含 `/` 的词无法删除 | P2 | P2 | 显式 404 | 汇总单 |

### PR #70 终审附带 P2（进汇总单）

- 单线程冷启动时词表回源失败，敏感输入仍发主模型（base 与 head 同样复现；fail-open，属既有行为，非本卡引入）。顾问 fable5 曾提示此点。
- 流读到一半主动关闭客户端会报错（base 同样复现）。

### DA2-LC-1 逐条复核（第二轮流式路径；codex-pi-sol；报告 `~/.local/state/delegate/20261201-151425-big-codex-pi-sol-llm-compat/report.md`）

| 编号 | 执行器 | 主脑 | 理由 | 去向 |
|---|---|---|---|---|
| F01 合法 SSE 中原样 UTF-8 U+2028/U+0085 被 `aiter_lines()` 拆分吞正文 | P1 | P2 | 现用网关无原样输出 U+2028 样本，按首轮 DA-LC-1 同样尺度暂列 P2，出现样本即重判 | 汇总单 |
| F02 兼容上游 `delta.content` 返回文本数组导致消费者 `''.join()` TypeError | P1 | P2 | 现用网关未见数组形态，列 P2 | 汇总单 |
| F03 收到 `finish_reason='stop'` 后上游仅发 `: ping` 保活且不关连接致永久挂起 | P1 | **P1** | 真实代理保活常见（Bifrost #6784），协程永久挂起且 `total_timeout` 无效 | #74 |
| A01 流内显式 `error` 帧被降成缺 `finish_reason` | P2 | P2 | 仍抛异常不静默成功 | 汇总单 |
