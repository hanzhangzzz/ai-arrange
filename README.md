# ai-arrange

> **主会话随你选，编排交给 arrange。**
> coding-agent CLI 之上的多模型委派编排层 — 向上请教专家，向下分发执行，凭证从不跨界。

*Model-agnostic delegation orchestration for coding-agent CLIs: consult experts up, delegate work down — built entirely on native capabilities, minimal policy surface.*

---

## 为什么需要它

如果你同时订阅了多家模型服务——Claude Code、Codex，加上 GLM / MiniMax / DeepSeek 的 coding plan——你大概每天都在干同一件事：**启动 session 之前，人肉判断这个任务该用哪个模型**。复杂调研开 Fable，简单问答开 MiniMax，写码看心情选 Codex 还是 GLM。

**你在承担 router 的工作。** 判断有心智成本，判断失误有真金白银的浪费，而会话中途任务性质变了，你只能忍着或者重开。

单一模型忠诚已经是认知陷阱；真正的答案是在前沿闭源与开源模型之间**编排**。但 2026 年年中的现实是：「输入任务 → 自动用对模型」在**主流 coding harness 里没有一个成品**——Claude Code 没有（[#44976](https://github.com/anthropics/claude-code/issues/44976) open）、OpenCode 没有（[#8456](https://github.com/anomalyco/opencode/issues/8456) open）、Pi 没有、Codex 的多 provider 通道还在收窄；网关层的自动路由成品（LiteLLM AutoRouter、Not Diamond）确实存在，但进不了订阅 CLI 工作流（[决策路径 §3.2.3 / §3.2.8](docs/decision-path.md)）。

ai-arrange 要补上的是其中唯一能安全落地的那一段：**session 内逐 turn 自动路由**——启动时用什么壳仍是你的自由（见下）；项目开启后，每个用户 turn 都先由当前 session 模型决定自己做、请顾问或下发执行。

## 核心洞察：路由的正确位置不在入口，也不在代理，而在编排

我们做了一轮完整调研（[决策路径全文](docs/decision-path.md)），三个事实决定了架构：

1. **不引入代理中间层的前提下，进程一旦启动，主会话的 provider 就钉死了。** 环境变量注入机制决定的；代理网关能打破这一点，但那条路被事实 3 封死。
2. **对不掌控消息历史的代理/透传层而言，会话级是跨 provider 路由唯一稳定的粒度。** thinking 签名、prompt cache、tool 链都是 provider 绑定的，代理层会话中途切换直接报错（LiteLLM [#26005](https://github.com/BerriAI/litellm/issues/26005) 至今 open）；连主打「每请求路由」的 LiteLLM AutoRouter，都要靠 session affinity 把自己退回会话级。（自建 harness 可以清洗后切换——Pi 就支持——但自建入口意味着和大厂拼交互体验，已独立排除。）
3. **订阅主链路必须官方直连。** Anthropic 2026 年 2 月明确、4 月起服务端执法：订阅 OAuth 不允许在第三方工具中使用。任何把订阅塞进自建代理的方案，都是把账号安全押在第三方项目每个版本的 diff 上。

把三条放在一起，结论清晰得近乎必然：

- **入口即壳，壳由人选。** 你用 Claude Code（订阅 Fable）、Codex、还是 `c N` 直启某家 provider 当主会话，是你的自由——这和 arrange 无关，任何壳都能当主脑。
- **编排才是核心层。** 真正可自动化的路由发生在「从主会话派生委派」的那一刻：每一次委派，都是一次全新的、干净的 provider 分配机会——新进程、新上下文、各走各的官方通道。

![ai-arrange 架构](docs/assets/architecture.svg)

## 双模式：同一个编排层，两个方向

主脑档位不同，委派方向自然分化为两个镜像模式：

![双模式](docs/assets/modes.svg)

**顾问模式（Consult-Up）**——便宜主脑，智力按需峰值采购：

```text
c 2                        # 主会话：GLM（你自己选的壳）
> 这个并发 bug 我修不动了
  └─ arrange ⇒ claude -p（Fable）一次性专家咨询，意见回填主会话
```

**任务下发模式（Delegate-Down）**——专家主脑，执行者集群：

```text
claude                     # 主会话：Fable（订阅直连）
> 把这 40 个文件的 API 全部迁移到 v2
  └─ arrange ⇒ c 0 -p × N 并行执行，结构化结果回收，专家只审不搬砖
```

这不是新发明——Claude Code 官方的 `opusplan`（Opus 规划、Sonnet 执行）就是家族内的任务下发模式。**arrange 做的，是把这个被验证过的模式开放到任意 provider**：CLI 层面的专家顾问 + CLI 层面的任务下发，两个方向由同一张「专家名册」驱动。

## 为什么风控暴露面最小

这是 ai-arrange 与所有代理网关方案的本质区别：

| | 代理网关（CCR / LiteLLM 等） | ai-arrange |
|---|---|---|
| 订阅凭证 | 经代理转发，依赖代理不破坏识别信号 | **永远官方客户端直连，不经任何中间层** |
| 第三方模型 | 经协议翻译，长尾兼容 bug | 各走各的官方端点 + 官方 API key |
| 实现机制 | 中间人改写请求 | **CLI 原生能力**：subagent · skill · hook · workflow · headless 调用 |
| 常驻服务 | 需要（代理进程 + 运维） | 不需要 |

每个模型都经由它自己的官方客户端或官方端点被调用，**凭证从不跨界**。没有 OAuth replay，没有请求改写，没有需要盯着上游 diff 的中间层。

> 诚实边界：「官方 CLI 的 headless 模式被编排层程序化驱动」与被明文禁止的 Agent SDK 场景之间的政策区别，尚无官方一手表述——我们视之为合理推断而非既证事实，已列入[观察哨](docs/decision-path.md#8-观察哨重评触发条件)持续跟踪。

## 与现有方案的关系

| 方案 | 位置 | 自动路由 | 跨 provider | 订阅安全 |
|---|---|---|---|---|
| Claude Code 原生 | harness | 无（#44976 open），有 `opusplan` 阶段切换 | 仅 Claude 系 | ✅ |
| claude-code-router v3 | 代理层 | 规则 + subagent 标签 | ✅ | ⚠️ OAuth 复用有政策风险 |
| LiteLLM AutoRouter v2 | 代理层 | 语义/难度分类（刚发布） | ✅ | ⚠️ 订阅透传×路由组合无成功案例 |
| Pi | harness | 无（手动切换） | ✅ | ⚠️（第三方 harness 的订阅 OAuth 用法，受 2026-04 执法约束，现状未核） |
| OpenCode + oh-my-opencode | harness | 半自动（委派选 agent） | ✅ | — |
| **ai-arrange** | **编排层（原生能力之上）** | **委派级自动分配** | **✅** | **✅（凭证不跨界）** |

我们不与任何一家竞争入口——恰恰相反，它们都是 arrange 的壳或执行器。

## 组成

1. **专家名册（experts registry）** — 能力与偏好的单一事实源：保存强项、成本等级、适用任务和 lane 引用；端点、协议、模型与凭证仍由 claude-lanes 管理。
2. **逐 turn 路由门** — Plugin 携带 `UserPromptSubmit` / `Stop` Hook。项目开启后，前者强制当前 session 模型先记录 `self / delegate-down / consult-up`，后者核验凭证；委派或咨询还必须留下带同一 `turn_id` 的执行尝试。Skill 只提供操作说明，不承担确定性触发。执行器子进程带深度标记，Hook 自动失效（防递归 fan-out）。
3. **执行器适配** — P0 包装 `claude -p` / `codex exec` / `c N -p` 的 headless 调用，JSON schema 强制结构化回收；`sf` 作为 P1 可选执行器，待合同实测后接入。
4. **进化闭环** — 每次委派留痕（任务特征、选择、结果质量），定期蒸馏回名册，形成面向个人工作流的偏好积累。

## 安装与项目开关

仓库根目录同时是 Codex / Claude Code Plugin 与本地 marketplace 源；Plugin 携带控制命令、Skill 与 Python 运行代码，不依赖全局 `arrange` PATH。Claude Code 按标准目录自动发现 `hooks/hooks.json`（manifest 不重复声明，避免重复加载）；Codex 的 Plugin manifest 不承载 lifecycle Hook，需由安装器增量登记到 `~/.codex/hooks.json`。两者不是同一种 `hooks` schema。

Claude Code 的命名控制命令是：

```text
/ai-arrange:on       # 当前项目开启；从下一个用户 turn 开始强制路由
/ai-arrange:off      # 当前项目关闭；立即恢复宿主正常逻辑
/ai-arrange:status   # 查看当前项目匹配到的状态
```

Codex 与 Claude Code 都可使用独占一个 turn 的 `ai-arrange on|off|status`（也识别 `/arrange on|off|status`）。CLI 等价命令如下。每个项目的开关独立保存在 `~/.config/ai-arrange/projects/<project-id>.json`，不会污染项目仓库；缺省为关闭，子目录按最长已登记祖先继承状态。

```bash
./scripts/arrange on --cwd /path/to/project
./scripts/arrange off --cwd /path/to/project
./scripts/arrange status --cwd /path/to/project
```

当前仓库已具备可安装 Plugin 结构；把它登记到用户 Plugin marketplace 属于宿主配置写入，需在安装阶段显式执行。

本地冷安装命令如下（会修改宿主配置，执行前应先确认）：

```bash
# Claude Code：marketplace + Plugin，lifecycle Hook 由 manifest 注册
claude plugin marketplace add /path/to/ai-arrange --scope user
claude plugin install ai-arrange@ai-arrange-local --scope user

# Codex：marketplace + Plugin，再增量登记两个 lifecycle Hook
codex plugin marketplace add /path/to/ai-arrange
codex plugin add ai-arrange@ai-arrange-local
/path/to/installed/ai-arrange/scripts/arrange hook-config install --host codex
```

Codex Hook 安装器先备份现有 JSON，只追加 ai-arrange 的 `UserPromptSubmit` / `Stop` 条目；重复安装幂等，`hook-config remove --host codex` 只移除自身条目。安装后的绝对 Plugin 路径应以 `codex plugin add --json` 的真实返回为准，不能猜测。

## 当前原型怎么跑

要求 Python 3.11+；使用第三方 lane 时另需已配置的 [claude-lanes](https://www.npmjs.com/package/claude-lanes)。名册只保存能力标签和 lane 编号，真实端点、协议、模型与凭证继续由 claude-lanes 管理。

```bash
# 查看可委派对象（输出不会包含端点或凭证）
python3 -m arrange.cli experts

# 执行一次只读委派；简报格式见 schemas/brief.schema.json
python3 -m arrange.cli run \
  --brief examples/brief.json \
  --expert codex-executor \
  --cwd /path/to/target-repo

# 同一 workflow 后续 turn：只续传已保存的明确 session ID
python3 -m arrange.cli run \
  --brief examples/brief.json \
  --expert codex-executor \
  --cwd /path/to/target-repo \
  --resume

# 生成预注册的匿名 A/B 运行计划（不调用模型）
python3 -m arrange.cli eval prepare \
  --tasks evals/ab-tasks.json \
  --output .arrange/eval-plan \
  --seed 20260716
```

每次运行保存完整 JSONL transcript、stderr 和决策日志。非零退出、超时、协议解析失败、模型自报失败、未声明写入都会硬失败；同一任务指纹连续失败两次后熔断。可写委派只允许在 Git worktree 中运行：执行后 Git HEAD / index 必须保持不变，工作区实际变更必须是简报 `claimed_files` 的子集。该边界是执行后的 Git 证据检查，不是 lane / Claude adapter 的 OS 级 sandbox，也不会静默回滚失败执行留下的改动。

Hook 强制入口位于 [`hooks/hooks.json`](hooks/hooks.json)，运行逻辑位于 `arrange/hook.py`。[`skills/arrange/SKILL.md`](skills/arrange/SKILL.md) 只解释简报、执行与验收合同；它是否被模型发现不影响逐 turn 门禁。执行器使用与活动进程绑定的随机 capability 启用递归豁免；仅伪造 `ARRANGE_DEPTH` / `ARRANGE_EXECUTION` 会 fail-closed。

### 当前验证状态（2026-07-23）

| 验证 | 结果 |
|---|---|
| 确定性测试 | 48 项通过：结构化回收、环境净化、capability 防递归、并行互斥、显式续传、写入边界、项目开关、逐 turn capability、未决 turn 队列、Claude 冒号控制命令、Stop 全阻断及异常分支防重入、启动器同名包隔离与失败显式化 |
| Hook 隔离 E2E | 关闭时零输出；开启控制 turn 放行；普通 turn 注入当前模型路由合同；无凭证 Stop 阻断；合法 capability 记录后放行；二次 Stop 显式暴露失败并终止循环；关闭后恢复零输出 |
| Plugin / Skill 校验 | Skill 与 Claude 原生 validator 通过；Claude/Codex 均完成隔离用户目录的 marketplace 冷安装，Claude 发现 2 个 lifecycle Hook，Codex 安装器幂等登记并随版本升级替换安装副本的绝对路径 |
| Codex validator 差异 | 本机静态 validator 拒绝 `commands` 字段，但同版本 Codex 的真实 `plugin add` 接受并安装成功，且已安装的官方/本地 Plugin 也使用该字段；当前以真实 ingestion 结果为准并保留差异记录 |
| 真实宿主 dogfood | Codex `gpt-5.4-mini` 在普通 turn 首次即记录 `self` 凭证并正确完成请求；Claude 0.2.2 于 2026-07-23 暴露 `/ai-arrange:on` 未被 Hook 原生识别、无 pending Stop 重入保护不可达的问题并形成循环。0.2.4 已在全新 Claude Haiku session 完成 `/ai-arrange:on → 普通 turn → /ai-arrange:off` E2E：控制轮均一次结束，普通 turn 先记录 `self` 再保持原始固定答复，三轮成本 `$0.0542285` |
| Codex 原生 E2E | 首轮成功；显式 `resume <session-id>` 第二轮成功且 session ID 一致 |
| Claude 原生 E2E | 首轮成功；显式 `--resume` 第二轮成功且 session ID 一致 |
| 本地 lane 8 E2E | 未通过：当前 `qwen-0.5b` 在 120 秒内未返回结构化结果 |
| 10 任务离线 A/B | r1/r2 共 36 runs 已完成；模型产物分别通过 15/16、11/16，累计 482,241 token / $2.655604。r2 低于 14/16 继续门槛，已停止且不运行 r3；**项目价值未由完整 A/B 证明**（见 [`evals/REPORT.md`](evals/REPORT.md)） |

## Roadmap

- **P0**（主体完成）：测试脚手架、专家名册、执行器包装、双宿主 Plugin 结构、项目级动态开关、逐 turn Hook 门禁与决策日志已落地；Claude / Codex 已完成真实用户目录安装和同 session 开启、普通 turn、关闭 dogfood。0.2.4 补齐真实 Claude 冒号控制入口，统一 Stop 防重入出口，并固定启动器导入根；发布验收要求继续包含真实新 session 控制命令 E2E，不能只依赖直接调用 Hook 的单元测试
- **P1**：补正确的专家直做对照臂后重启价值评测；蒸馏闭环（日志 → 名册）；skills-flow 作为可选执行器接入
- **P2**：workflow 级编排模板；观察哨触发的网关层重评（详见[决策路径 §8](docs/decision-path.md#8-观察哨重评触发条件)）

## 深入阅读

- **[决策路径全文](docs/decision-path.md)** — 为什么不自建入口、为什么不上代理网关、为什么 LiteLLM/CCR 今天还不行：每个判断的证据（源码、issue、官方文档，全部标注证据等级）。

## 相关积木

- [claude-lanes](https://www.npmjs.com/package/claude-lanes) — provider 池与 headless 执行通道（`c N -p`）
- skills-flow — 确定性 Skill DAG 编排引擎，节点级 provider 注入
- ai-twin — Stop hook 决策孪生，「hook → 分类 → 结构化决策」链路与 DNA 蒸馏模式的验证者

## 致谢与灵感

- [omarsar0](https://x.com/omarsar0) 关于多模型编排取代单一模型忠诚的观点
- [Databricks coding-agent benchmark](https://www.databricks.com/blog/benchmarking-coding-agents-databricks-multi-million-line-codebase)（2026-07）——harness 效率与模型选择是两个独立的优化维度，而智能路由属于 harness 之上的编排层
- oh-my-opencode 的类别委派实践——委派即路由的社区旁证

## License

待定（开源发布前确定）。

---

*ai-arrange：让每一次委派，都是一次正确的模型选择。*
