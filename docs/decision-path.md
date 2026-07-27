# ai-arrange 决策路径（Decision Path）

> 本文完整记录 ai-arrange 从问题提出到架构定型的调研与决策过程，供后来者审计每一个判断的依据。
> 所有事实性结论标注证据等级：**【一手】** 官方文档 / 源码 / issue 原帖；**【二手】** 博客 / 媒体报道；**【本地】** 本机仓库源码实读；**【推测】** 无直接证据。
> 调研执行日期：2026-07-16。生态事实以该日期为快照，过期请以观察哨（第 8 节）为准重新核实。

---

## 0. 一页结论（TL;DR）

**目标**：在 coding-agent CLI 里直接输入任务和对话，不关心用什么模型，由系统自动让合适的模型 / provider 完成任务。

**结论**：不做新入口，不上代理网关。以「**编排层**」为核心——

- 主会话的「壳」（Claude Code 订阅 / Codex 订阅 / 任意 provider 直启）由用户自由选择，与 ai-arrange 无关；
- ai-arrange 负责从主会话中**派生委派**：向上咨询专家（**顾问模式 Consult-Up**），向下分发执行（**任务下发模式 Delegate-Down**）；
- 项目开启后，以 `UserPromptSubmit` Hook 保证每个用户 turn 先由**当前 session 模型**作路由决策，以 `Stop` Hook 核验决策与委派执行凭证；Hook 不调用独立分类模型；
- 实现手段全部使用 CLI 原生工具级能力（skill / subagent / hook / workflow / headless 调用），每个模型经由它自己的官方客户端或官方端点被调用，**凭证从不跨界 → 风控暴露面最小**（该结论的边界见 3.2.4 边界注记，已列入观察哨）。

**支撑这个结论的三个不可回避的事实**：

1. **不引入代理中间层的前提下，进程一旦启动，主会话的 provider 就钉死了**——环境变量注入机制（`ANTHROPIC_BASE_URL` 在进程出生时注入）决定的；代理网关是唯一例外（见 §2 表 B 行），而代理路线被事实 3 与 D3 封死。【本地】
2. **对不掌控消息历史的代理/透传层而言，会话级是跨 provider 路由唯一稳定的粒度**——thinking 签名、prompt cache、tool_use 链全是 provider 绑定的，代理层会话中途切换即报错；连主打「每请求路由」的 LiteLLM 都要靠 session affinity 退回会话级。自建 harness 可清洗消息历史后切换（Pi 支持，3.2.5），但自建入口已被 D1 独立排除。【一手】
3. **订阅主链路必须官方直连**——Anthropic 对「订阅 OAuth token 在第三方工具中使用」的政策于 2026-02 明确、2026-04 服务端全面执法，经代理转发存在真实的封号风险。【一手 + 二手】

---

## 1. 问题定义

### 1.1 痛点

用户同时订阅多家模型服务（Claude Code、Codex，以及 GLM / MiniMax / DeepSeek 等开源系 coding plan），当前工作流：每次启动 session 前，**人肉判断**任务类型，手动选择入口——复杂调研用 `claude`（Fable/Opus），简单问答和固定 skill 执行用 `c 0`（MiniMax），代码任务视情况 `codex` 或 `c 2`（GLM）。

**人在承担 router 的角色**。这带来三个成本：

- 每次启动前的心智负担（判断 + 选择）；
- 判断失误的浪费（简单任务用了贵模型，复杂任务用了弱模型返工）；
- 会话中途任务性质变化时，无法中途换模型，只能忍受或重开。

### 1.2 目标

session 内输入任务 → **逐 turn 自动路由**：项目开启后，每个用户 turn 都由当前 session 模型决定「自己做 / 请顾问 / 下发给谁」，Hook 负责强制经过与凭证核验。覆盖全类型任务（coding / 问答调研 / skill 执行）。

### 1.3 非目标

- **不自动化「启动时选壳」**：主会话用什么模型是用户的一次性自由选择（论证见 D5）——§1.1 的痛点 1 因此保留为人工动作，V3 的衡量范围相应限定在 session 内；
- 不做通用 chat 前端，不与 Claude Code / Codex 比拼交互体验；
- 不追求「绕过订阅计费」——所有订阅按官方方式使用；
- 不引入需要长期运维的常驻服务（代理、网关、daemon），除非收益明确压倒成本。

### 1.4 触发背景

外部触发是 AI 研究者 omarsar0 的观点：*单一模型忠诚已成认知陷阱，明智的构建者在前沿闭源与开源模型间巧妙编排；应用层应在结构化工作流深度中取胜，而非与实验室比拼智能。* 本项目正是这句话在 CLI 工作流上的具体化。

---

## 2. 解法空间：路由可以发生在哪一层？

「路由 = 给任务分配 provider」。但**分配的时机**受硬约束限制，物理上只有四个候选位置：

| # | 位置 | 能分配什么 | 说明 |
|---|------|-----------|------|
| A | **自建全新入口 CLI**（在 Claude Code / Codex 之上再包一层） | 一切 | 需要复刻两家大厂最强产品的交互体验 |
| B | **代理网关层**（`ANTHROPIC_BASE_URL` → 本地网关，每个 HTTP 请求现分） | 任何请求 | 唯一能把「启动时」和「会话中」统一掉的位置 |
| C | **启动时**（进程出生前注入环境变量，claude-lanes 机制） | 主会话用谁 | 即当前的人肉路由点 |
| D | **会话内委派时**（新起 subagent / headless 子进程） | 子任务用谁 | 主会话已钉死，但每次委派都是一次全新的分配机会 |

**边界澄清**：Hook 不能改变当前 session 的模型，也不承担语义分类。`UserPromptSubmit` 是确定性入口门，要求当前 session 模型决定是否派生新执行器；`Stop` 是凭证门，阻止未完成路由决策或未尝试所选执行路径的 turn 结束。真正的跨 provider 路由仍发生在独立委派进程。【本地】

---

## 3. 调研事实

### 3.1 存量积木盘点（本地仓库实读）【本地】

#### 3.1.1 claude-lanes（自研，bash + 零依赖 Node）

- **机制**：`c N` 把 lane N 的 `ANTHROPIC_BASE_URL` + token 注入环境后 `exec claude`。进程出生时钉死 provider，无 daemon、无运行时切换。
- **provider 池**：已配置十余条真实 lane（MiniMax M3 / DeepSeek v4 / GLM-5.x / MiMo / 本地小模型等），全部是各厂官方的 Anthropic Messages 兼容端点 + 官方 API key。
- **headless 一次性执行**：`c N -p "task"` 是被发布门禁正式验收的路径（AGENTS.md 验收用例），参数原样透传给 claude，退出码即 claude 的退出码——**任何 lane 都可以被程序化调用**。这是委派层的执行基础。
- **扩展成本**：新增一个 Anthropic 协议 provider ≈ 配置文件加 2 行；OpenAI 协议上游经内置本地翻译代理接入。

#### 3.1.2 skills-flow（自研，Python）

- **机制**：确定性 Skill 编排引擎。DAG 调度 + 每个节点一个独立 `claude -p` 子进程（上下文隔离）+ 文件系统 artifact 协议。
- **关键联动**：`sf skill -c N` 直接读 claude-lanes 的配置，把 lane N 的 provider 环境**仅注入子进程**——**节点级 provider 分配已经实现**。
- **边界**：执行器目前只有 Claude Code CLI 一种（`--provider codex` 只影响 skill 发现路径，不影响执行）；业务失败时 CLI 退出码仍为 0（已知缺口，程序化消费需读 `state.json`）。

#### 3.1.3 ai-twin（第三方·只读）

- **机制**：Claude Code Stop hook → 采集 transcript 上下文 → 子进程 LLM 调用（JSON schema 强制结构化输出）→ 五类分诊决策（allow / block 注入伪用户回复 / escalate 交回真人），带链深安全阀。
- **对本项目的意义**：证明了「hook → 便宜模型分类 → 结构化决策」这条链路可行且经过充分测试（245 个测试函数）；同时证明了 Stop hook **不是路由点**（轮末触发、无 re-route 能力）。它的「决策 DNA 蒸馏」模式是路由表进化闭环的直接参考。

**三仓库组合已具备的能力**：启动期选 provider（lanes）+ 编排期隔离执行（skills-flow）+ 轮末决策分诊（ai-twin）。**缺的是**：把「任务 → provider」的分配决策自动化，并让它发生在正确的位置。

### 3.2 生态全景（2026-07-16 网络调研）

#### 3.2.1 Claude Code 原生能力【一手】

- **没有任务级自动路由**。feature request 处于 open 状态（anthropics/claude-code#44976：*Auto model routing by task type*）。原生最接近的是 `opusplan` 别名（规划阶段用 Opus、执行阶段用 Sonnet）——**官方已有「按阶段换档」的同构先例，但只限 Claude 家族**。
- subagent frontmatter 的 `model` 字段：接受档位别名 / 完整模型 ID / `inherit`；**挂网关时任意字符串直通不校验**（"Claude Code passes any string through without checking it"，model-config 文档）。
- 分层模型环境变量：`ANTHROPIC_DEFAULT_{FABLE,OPUS,SONNET,HAIKU}_MODEL` + `CLAUDE_CODE_SUBAGENT_MODEL`（`ANTHROPIC_SMALL_FAST_MODEL` 已弃用）。claude-lanes 已在使用这套机制。
- **官方网关立场**（llm-gateway 文档原文）：承认「官方客户端 + 订阅登录 + 网关转发到 Anthropic」形态；同时声明 *"doesn't support routing Claude Code to non-Claude models through any gateway"*——不支持 ≠ 禁止，但出问题不管。

#### 3.2.2 claude-code-router v3（musistudio/claude-code-router）【一手】

- 35.8k stars，周更（v3.0.14，2026-07-15），已从 CLI 演进为本地网关桌面端（"CCR Desktop"），可同时接管 Claude Code / Codex 等。
- 路由能力：请求级规则路由 + 自定义 JS router + **subagent 级标签路由**（`<CCR-SUBAGENT-MODEL>provider/model</CCR-SUBAGENT-MODEL>`）+「模型描述驱动」机制（把模型清单注入 Agent 工具描述，让主模型自主选择）。GLM / MiniMax / DeepSeek 均有预设。
- **风险**：v3 支持导入 Claude Code 的订阅 OAuth 当 provider 复用登录态——该用法撞上 Anthropic 政策执法（见 3.2.4），有封号风险【二手】。纯 API key 模式无此问题，但主链路过代理仍受第三方项目改写行为的牵连（见 3.2.3 反例 2 同类机制）。

#### 3.2.3 LiteLLM Proxy + Auto Router v2（深挖）【一手为主】

概念上最接近终态的方案（代理层每请求自动路由），逐项查证结果：

- **Auto Router v2**（2026-07-13 官方博客发布）：complexity / semantic / adaptive 合并为 `auto_router/complexity_router`；分类器只读**最后一条含文本的 user 消息 + 最后一条 system 消息**（源码证实），支持 heuristic（亚毫秒）/ LLM 分类器 / 语义关键词三种模式；决策日志可 grep（`cause=...`）。
- **session affinity**（识别 `X-Claude-Code-Session-Id`、首轮定型后钉住会话）：**2026-07-14 才合入，仅存在于 v1.94.0-dev.1**，最新稳定版不含（PR #33126）。
- **订阅 OAuth 透传 × 自动路由组合：零成功案例 + 三个结构性反例**：
  - issue 24436：混跑订阅 OAuth + 第三方 provider 时，OAuth 头被转发给第三方导致 403，"very inconsistently"；
  - issue 29572：LiteLLM 改写 system 消息剥掉了 Anthropic 用于识别 Claude Code 的信号块，触发 429——**实锤了 Anthropic 服务端靠可被代理改写破坏的信号做订阅执法**；
  - issue 26005（**至今 open**，修复 PR 未合并）：用户做的正是「GLM 接简单档、Claude 接复杂档」，会话中途切换时 thinking 块签名跨 provider 不互认，直接 400。
- **兼容性矩阵**：官方每日矩阵只覆盖 Claude 模型的五种接入（Anthropic 直连 14/14 全绿）；GLM / MiniMax / DeepSeek 不在矩阵内。MiniMax 的 Anthropic 兼容端点是官方支持的 provider；GLM / DeepSeek 只有 OpenAI 格式路由，Anthropic 格式需 `anthropic/ + api_base` 覆盖注册（可行但无人公开跑通，且 count_tokens 会错打公网，open bug）。
- **运维税**：翻译层长尾 bug（issue 30043 "Critical Hotfix Request" open）、长跑 RAM 增长、2026-03-24 PyPI 供应链投毒事件（1.82.7/1.82.8 恶意版本，约 40 分钟窗口）。
- **诚实结论**：全 API key + 固定映射 = 成熟度中高；叠加 auto_router = 实验级（核心特性在 dev 版）；叠加订阅 OAuth 混合计费 = **不推荐**（零成功案例 + 结构性反例）。

#### 3.2.4 Anthropic 订阅政策与执法【一手 + 二手】

- 2026-02-19 法务页明确：*"Using OAuth tokens obtained through Claude Free, Pro, or Max accounts in any other product, tool, or service — including the Agent SDK — is not permitted"*；
- 2026-04-04 起服务端做客户端身份校验，第三方 harness replay 订阅 OAuth 的路线全部失效（错误文案 *"This credential is only authorized for use with Claude Code"*），有封号先例【二手】；
- 结论：**订阅额度只能通过官方客户端直连使用**。任何把订阅 OAuth 放进自建代理的方案，等于把账号安全押在第三方项目每个版本的请求改写行为上。
- **边界注记【推测】**：本项目经官方 CLI 子进程（`claude -p`）程序化消耗订阅额度。它与被明文禁止的 Agent SDK 场景（同为官方代码、同被程序化驱动）之间的政策区别，未见官方一手表述。本文将「官方客户端二进制 + 凭证不跨界 = 合规」视为合理推断而非既证事实，因此全文使用「风控暴露面最小」而非「零风险」，并列入 §8 观察哨。

#### 3.2.5 Pi（earendil-works/pi）与 Databricks benchmark 澄清【一手 + 二手】

- Pi 是极简 coding agent（4 内置工具、系统提示 <1000 tokens），25+ provider（含订阅 OAuth：Claude Pro/Max、ChatGPT、Copilot），`pi -p` / `--mode json` / `--mode rpc` 全 headless，会话中可切模型。**没有自动路由**——模型选择永远显式。（注：Pi 的订阅 OAuth 支持与 3.2.4 的执法叙述存在张力——第三方 harness 的订阅用法是否获豁免未核实，README 对比表因此对 Pi 标 ⚠️。）
- Databricks benchmark（官方博客 2026-07-08）中的 Pi 就是该项目（Matei Zaharia 推文点名 @badlogicgames）。**准确解读**：同一模型（Opus 4.8 / GPT 5.5）跑在 Pi harness 下，每轮上下文约为官方 harness 的 1/3，成本约一半，成功率统计学持平（85% vs 87%）——**省的是 harness 的钱，不是换模型的钱**。这说明「harness 效率」和「模型路由」是两个独立的优化维度。
- 同一 benchmark 促成 Databricks 把 GLM 5.2 设为默认编码模型（$1.28/任务 vs Opus $1.94），并宣布在网关层（Unity AI Gateway / Omnigent meta-harness）做智能路由——**行业共识：自动路由放在 harness 之上的编排/网关层，而不是塞进某个 CLI**。

#### 3.2.6 OpenAI Codex CLI【一手】

- **多 provider 能力在收窄**：`wire_api = "chat"`（Chat Completions）已于 2026-02 移除（openai/codex Discussion #7782），GLM / DeepSeek 等纯 Chat Completions 端点无法直连，必须过协议转换层。
- 实验性 multi-agent（`[features] multi_agent = true`）支持 per-agent 模型覆盖，但**只限 OpenAI 系模型**。
- `codex exec` headless 成熟（`--json` / `--output-schema` / `resume`）——**作为「执行器」很好用，作为「开放路由的入口」已排除**。

#### 3.2.7 OpenCode（anomalyco/opencode）【一手】

- 186k stars、日更。per-agent 绑不同 provider/model 是**原生一等公民**（agent 配置直接写 `model`），75+ provider。
- **自动路由同样缺位**（issue #8456 open）。社区方案 oh-my-opencode 的做法：给每个专职 agent 绑不同模型，**主 agent 委派时按类别选 agent**——路由决策由主 agent 的委派行为完成，而非独立 router。**这与 ai-arrange 的委派路由同构，是该模式可行性的社区旁证。**

#### 3.2.8 独立语义路由服务【一手 + 二手】

- OpenRouter `auto`（Not Diamond 驱动）、Not Diamond（已转型「coding agent 模型路由」SaaS）、Arch-Router（1.5B 路由小模型，arXiv:2506.16655）：均为请求级语义路由，接入 Claude Code 都需要经代理转接——**受制于 3.2.3 / 3.2.4 的同一组约束**。
- RouteLLM（lmsys）：研究项目，2024-08 后停滞，排除。
- Claude Code hooks 生态的轻量方案（如 claude-model-router-hook，UserPromptSubmit 关键词分类切档）：只在 Claude 家族内切档，订阅安全，但无真语义分类、不能跨 provider——思路可借鉴，能力不够。

---

## 4. 决策记录（ADR 风格）

```mermaid
flowchart TD
    G["目标：输入任务 → 自动用对模型"] --> W{"路由在哪一层实现？"}
    W --> A["A. 自建全新入口 CLI"]
    W --> B["B. 代理网关层<br/>CCR v3 / LiteLLM AutoRouter v2"]
    W --> C["C. 启动时选 provider<br/>（claude-lanes 入口）"]
    W --> D["D. 会话内编排委派<br/>subagent / hook / workflow / headless"]
    A --> A1["与 Claude Code / Codex 拼交互体验<br/>= 与大厂拼最强产品"]
    A1 --> AX["排除"]
    B --> B1["订阅 OAuth 进代理：零成功案例，<br/>执法收紧（issue 24436 / 29572）"]
    B --> B2["跨 provider 中途切换即炸<br/>（issue 26005 open）"]
    B1 --> BX["暂缓 → 观察哨"]
    B2 --> BX
    C --> C1["壳的选择本来就是用户自由<br/>入口 = 壳，与编排解耦"]
    C1 --> CK["归还给用户"]
    D --> D1["对代理 / 透传层：会话级才稳定<br/>编排层以独立委派切换 provider"]
    D1 --> DK["✅ ai-arrange 核心"]
```

### D1 自建全新入口 CLI —— 排除

要做到与 Claude Code / Codex 相同的交互体验，等于和两家大厂比拼它们的最强产品。不现实，且与「应用层在工作流深度取胜」的定位背道而驰。

### D2 以 Codex 为入口做开放路由 —— 排除

chat wire_api 已移除、multi-agent 只限 OpenAI 系（3.2.6）。Codex 降级为优秀的**执行器**（`codex exec`）。

### D3 代理网关层（CCR / LiteLLM）—— 暂缓，设观察哨

概念上最优雅（唯一能统一所有分配时机的位置），但今天被两个事实卡死：

1. **政策**：订阅主链路进代理 = 把账号安全押在第三方项目的 diff 上（3.2.3 反例 2、3.2.4）；
2. **技术**：每请求跨 provider 路由在有状态 coding 会话里是伪命题，实际粒度退化为会话级（3.2.3 issue 26005 + session affinity 的存在本身）。

代理层能做而现有机制做不到的，只剩「启动那一刻替你选 provider」——而这不需要代理。重评条件见第 8 节。

### D4 等待官方原生路由 —— 不等

anthropics/claude-code#44976 与 anomalyco/opencode#8456 都还 open；且即使落地，大概率仍限自家/已接入模型池，不解决跨订阅编排。

### D5 启动时入口路由 —— 归还给用户（关键转折）

调研初期曾把「入口粗路由」（启动时用便宜模型分类、自动选 lane）列为独立阶段。**最终判断：入口即壳，壳由人选。**

理由：主会话用什么壳（`claude` 官方订阅 / `codex` / `c N` 直启某 provider）本质是用户的一次性自由选择，成本极低、且往往承载用户对本次工作的主观预期（“这个 session 我就想用 Fable”）。把它自动化收益有限，还让 ai-arrange 与入口工具耦合。**ai-arrange 应当对壳保持完全中立**——任何壳都能当主脑。

### D6 收敛：编排层是核心 —— 采纳

由三个事实（第 0 节）推导 + D5 的解耦，最终架构收敛为：

> **壳（用户选）→ 编排（arrange 核心）→ 执行（provider 池）**

委派方向天然产生两个模式（见第 5 节），且实现手段全部是 Claude Code / Codex 原生工具级能力（subagent / hook / skill / workflow / headless CLI），每个模型走自己的官方客户端或官方端点，凭证从不跨界。

---

## 5. 定型洞察：壳与编排分离，双模式统一

把 D5 + D6 放在一起，得到本项目真正的价值主张：

**主脑可以极其灵活（也应该极其灵活），编排才是核心层。**

同一个编排层，按主脑档位自然分化出两个方向：

| 模式 | 主会话（壳） | 委派方向 | 典型场景 |
|------|------------|---------|---------|
| **顾问模式 Consult-Up** | 便宜模型（GLM / MiniMax） | 向上咨询专家（Fable / GPT-5.5，一次性、无状态） | 日常执行中遇到疑难 bug、架构决策、方案评审 |
| **任务下发模式 Delegate-Down** | 专家模型（Fable / Opus） | 向下分发执行者（便宜模型 × N 并行） | 规划审查留给专家，批量改写 / 测试 / 调研 / 文档外包 |

两个模式是同一个编排层的镜像：**「谁贵谁便宜」只是专家名册里的属性，委派逻辑完全对称**。

官方生态里已有同构先例——Claude Code 的 `opusplan`（Opus 规划、Sonnet 执行）就是家族内的 Delegate-Down【一手，3.2.1】；oh-my-opencode 的类别委派是社区版旁证【一手，3.2.7】。ai-arrange 的差异化不在委派模式本身（oh-my-opencode 已在 OpenCode 单一 harness 内实现类别委派），而在**订阅安全（凭证不跨界）+ 壳中立 + 进化闭环三者同时成立**——这个组合现有方案未做到。

顺带回答「简单任务不叫醒 Fable」：在顾问模式下它被更优雅地解决了——你直接用便宜壳开 session，Fable 只在真正需要时被按需采购一次。

---

## 6. 最终架构

![ai-arrange 架构](assets/architecture.svg)

| 层 | 职责 | 归属 |
|----|------|------|
| **壳层** | 主会话交互、上下文管理 | 用户自由选择（Claude Code / Codex / `c N`），与 arrange 无关 |
| **编排层（核心）** | 专家名册、委派决策、执行器适配、决策留痕与进化 | **ai-arrange** |
| **执行层** | headless 一次性执行、结构化返回 | `claude -p` / `codex exec` / `c N -p` / `sf`（skills-flow DAG） |

### 编排层组件

1. **专家名册（experts registry）**：能力与偏好的单一事实源，保存强项、成本等级、适用任务和 **lane 引用**；provider 端点、协议、模型名与凭证仍以 claude-lanes 配置为传输事实源，名册不得复制这些易漂移或敏感字段。主脑委派与自动分类共用这一张表。
2. **逐 turn 委派决策**：Claude Plugin manifest 与 Codex 用户 lifecycle 配置分别注册 `UserPromptSubmit` / `Stop` Hook（两宿主的 Plugin `hooks` schema 不同，禁止假装统一）。前者仅注入低 token 的强制合同和一次性 capability，路由判断仍由当前 session 模型完成；后者核验当前 session 的未决 turn 队列和不可变凭证。`self` 记录后可直接执行，`delegate-down / consult-up` 还必须通过带同一 `turn_id` 的 `arrange run` 留下真实执行尝试。项目开关按规范化路径保存在用户配置目录，默认关闭；Skill 只作为说明和显式操作入口，不再承担自动触发。同一用户权限下不能密码学证明 shell 命令一定由某个模型 actor 发出，真实 transcript 只提供可审计证据，不夸大为身份认证。
3. **执行器适配**：P0 包装 `c N -p` / `codex exec` / `claude -p` 的 headless 调用，统一结构化结果回收；`sf` 仅为 P1 可选执行器，接入前必须实测其失败退出码与 transcript 合同，不能因文档列名而视为已支持。
4. **决策日志 → 个性化偏好积累**：每次委派记录（任务特征、选择、结果质量）落 jsonl，定期蒸馏回专家名册。它能形成面向个人工作流的反馈积累，但在真实数据证明跨用户优势前不声称构成壁垒。

### 上下文保真设计（Context Contract）

架构定型后的第一个压力测试问题：**动态委派是否引入「上下文不一致」变量？** 单一 session 不换模型时，全部执行上下文、输入输出、日志天然对当前模型可见；委派则必然经历打包 → 修改/截断 → 摘要返回。

**正面回答：这个变量不可能为零——委派必然存在信息边界，声称无损的方案都不诚实。** 但两个事实改变问题性质：

- **它不是 arrange 引入的新变量**。Claude Code 原生 subagent（打包 prompt 进、摘要出）与长会话 compaction（上下文被摘要截断）早已存在——留在单一 session 里从来不等于无损，只是损耗方式不可见、不可控。
- **全可见 ≠ 全有效**。Databricks benchmark（3.2.5）：Claude Code 每轮送 742k tokens 上下文，Pi 只送 237k，成功率统计学持平——session 中大部分「天然可见」的上下文并不承载任务成败；干净聚焦的委派简报在自包含任务上经常优于稀释的全量上下文。

设计目标因此不是消灭边界（等于不委派），而是：**跨越边界的内容显式、以指针为主、可验收、可恢复；且只在边界成本低于收益时跨越。** 五条机制：

| # | 机制 | 内容 |
|---|------|------|
| 1 | **耦合度守门** | 委派决策的第一道门是「任务需要多少本 session 上下文」，排在成本与能力之前。三档操作化判据——**低**：委派简报五段式写完后，不需引用任何本 session 对话内容（例：批量迁移、独立调研、固定 skill）；**中**：简报需携带本 session 已落盘的决策或文件（例：按本次评审结论修改一批调用点）；**高**：验收标准本身依赖本 session 未落盘的隐性决策（例：「按我们刚才讨论的方向重构」）。低可委派，中先落盘再委派，高不委派。不确定时偏向不委派——错误保留的代价（多花贵模型 token）与错误委派的代价（质量事故 + 返工）不对称，阈值保守。 |
| 2 | **指针过界** | coding 场景的天然红利：最重的上下文在文件系统里，不在对话里。代码 / 日志 / 配置是两个进程共享的持久层，执行器自己读原文，永远比主脑转述保真。需要转述的只剩纯对话层内容（用户偏好、拍板记录），小而可控。 |
| 3 | **全程留痕** | `claude -p --output-format stream-json` / `codex exec --json` 天然输出全量事件流，每次委派把完整 transcript 落盘 run 目录，主会话拿到**结构化摘要 + transcript 路径**。信息是有损压缩 + 无损存档，而非丢失；摘要不够时随时回查（模式已被 skills-flow 的节点级 stdout.log 验证）。 |
| 4 | **亲和续传** | 「多个 turn 走不同 provider」拆开看：独立工作流之间换 provider 无害；**同一工作流的多个 turn 钉在同一个执行器会话上续传**。规格：执行器包装持久化每个工作流的 session-id，续传显式 `resume <session-id>`——禁用 `--last` 类全局指针（多工作流并行时会串号）；resume 失败＝硬错误上抛并落日志，禁止静默 fallback 到新会话。2026-07-16 实测：Codex 与 Claude 的首轮、显式 resume 均成功，且各自两轮 session ID 一致。形成两级上下文局部性：主会话 + 各工作流执行器会话，各自内部完整，靠简报与报告连接。这正是 LiteLLM session affinity 想在代理层猜的事——在编排层是显式管理，不用猜。 |
| 5 | **验收兜底** | 委派简报自带验收标准，优先写成可执行命令或可观察断言；主脑对返回结果验证。不达标的委派记入决策日志；同一任务指纹连续失败 2 次即熔断，停止自动委派并暴露失败，禁止在模型间无限重试。**Consult-Up 分叉**：便宜主脑无力评审专家意见本身，验收对象改为「意见落地后的可观测效果」（编译通过 / 测试通过 / bug 复现消失），而非对意见评分。残余损耗被看见、被学习，不会静默累积污染下游。 |

**委派简报（delegation brief）标准结构**（P0 执行器包装的输入规格）：

```text
目标          要做成什么（一句话）
文件指针      涉及的路径清单 —— 执行器自己读原文，不转述；
              兼作并行互斥声明：文件集合两两相交的子任务禁止并行（强制串行化）
既定约束      本 session 已确认的决策 / 用户偏好 / 禁区
已排除死路    试过不行的方案，防止重走
验收标准      主脑用什么判定结果合格
```

**两条安全硬规则**（由执行器包装强制执行，不是约定）：

- **防递归**：包装启动子进程时注入 `ARRANGE_DEPTH=<n+1>` 和随机执行 capability；Hook 只有在 capability 对应当前项目、且登记它的父执行器进程仍存活时才自禁用。仅伪造公开环境变量会 fail-closed。否则项目级 Hook 会在执行器子进程中再次触发，形成递归 fan-out。
- **环境净化**：从 lane 壳（`c N`）派生执行器时，包装先清除继承的 `ANTHROPIC_BASE_URL` / token 等 lane 注入变量，再按名册目标重新注入。否则「Fable 专家」按 POSIX 环境继承静默打到便宜端点，而日志记着 expert=Fable——最恶性的静默降级。
- **写入边界**：执行前后比较工作区状态，实际变更文件必须是简报声明文件集的子集；发现越界改动立即判失败并记录证据，不静默回滚或掩盖。无法取得可靠 diff 的非 Git 工作区，禁止执行声明为可写的委派。

---

## 7. 价值衡量与验证

> 本节在 P0 动工前**预注册**：指标、对照方法、失败判据先于实现固化，避免事后合理化。实现次序上**验证能力先于功能**（见 7.8）。

### 7.1 价值主张的可证伪化

「有没有效果」不可衡量，命题才可衡量。ai-arrange 实际主张四件事：

| # | 命题 | 可证伪形式 |
|---|------|-----------|
| V1 | **省钱**：贵模型 token 花在刀刃上 | **按模式拆口径**——Delegate-Down：同任务量下贵模型 token 下降 ≥ 30%（对照＝纯专家壳直做）；Consult-Up：总成本低于「同任务纯专家壳直做」且质量达标（其贵模型消耗基线为 0、只增不减，「下降」口径对它无定义） |
| V2 | **不降质**：委派不让结果变差 | 委派臂成功率点估计不低于对照臂 −10pp（**预注册非劣边界**，报告区间；样本量不支持显著性检验，见 7.7） |
| V3 | **省心**：session 内不用自己想「这活该谁干」 | 用户手动干预 / 纠正路由的次数下降 |
| V4 | **进化**：名册越用越准 | 在固定、带标准答案的 holdout 路由集上，更新后准确率不得低于更新前；训练集一致率不作为成功证据 |

### 7.2 北极星指标：每成功任务成本（cost per successful task）

该口径由 Databricks benchmark 立住（3.2.5；The Register 的标题即 *"AI cost calculation has to consider task completion rates, not just token costs"*）：**便宜但失败的委派比昂贵但成功的直做更贵**——返工吃掉一切节省。

由此推出铁律：**质量（V2）是红线不是权衡项**。「省了 40% 但成功率掉了 10%」判负。这是 Goodhart 防线：防止系统学会用降质换省钱。

### 7.3 数据底座：决策日志即衡量系统

不引入新机制——P0 组件里的决策日志 jsonl，schema 按衡量需求设计，衡量即免费：

```text
任务特征    类型、耦合度估计、简报摘要
决策        委派 / 不委派、选了谁、依据（名册哪一条）
成本        预估 vs 实际（tokens / 耗时 / 换算金额）
结果        验收通过 / 返工次数 / 主脑兜底重做 / 失败阶段与原始错误
干预        用户是否手动纠正了本次决策（V3 的直接数据）
```

返工与主脑兜底是不可美化的失败信号。遵循「禁止静默兜底」：委派失败必须记录为失败，不得被主脑默默重做后消失。日志采用原子追加；日志无法持久化本身就是硬失败，调用方不得收到“委派成功”。

**成本口径预注册**：订阅臂同时报告实际 token/时长与“订阅边际现金成本不可观测”，不得伪造按 token 金额；API-key 臂按运行当日固定价格快照换算，并在报告中记录币种、价格来源与快照日期。两者可比较资源消耗与任务成功率，但现金成本比较必须标注口径差异。

**写入责任方**：委派记录由执行器包装强制落盘（确定性代码路径）；「不委派」决策没有确定性组件经手，只能由主脑自报（轻量记录命令）——**该数据天然不完备**，依赖它的漏派率只能作为下界估计（7.5 相应标注）。

### 7.4 功能验证分层：确定性归测试，随机性归 eval

**确定性层（传统测试，P0 门禁）**：

- 执行器包装：委派简报进 → 命令拼装正确、lane 环境注入正确、结构化结果过 schema 校验、transcript 落盘、超时 / 非零退出码如实上抛；
- **环境净化**：从 lane 壳派生专家执行器时命中名册指定的真实端点（继承的 lane 变量被清除）；
- **防递归**：执行器子进程内委派指引不生效（`ARRANGE_DEPTH` 深度防护）；
- **并行互斥**：文件集相交的两个子任务被强制串行化；
- 亲和续传：同一工作流两次委派命中同一执行器 session（显式 `resume <session-id>`）；两个工作流交错续传不串号；resume 失败硬报错、不静默降级到新会话；
- 日志完整性：每次委派必有记录、字段完备。

集成测试用**本地小模型 lane 当执行器**跑真实端到端——真实进程、真实注入、真实回收，成本近零。

**行为层（eval）**：

- **路由决策 eval**：带标准答案的路由用例集（「这类任务该给谁 / 该不该委派」），主脑重复采样 N 次报告准确率与方差——模型输出有方差，单次对比无意义；
- **回归活水**：真实使用中的典型委派案例（尤其失败案例）经 session-to-eval 蒸馏为回归 case；
- **名册更新过 eval 门禁**：固定 holdout 准确率下降则不采用（validation-gated，复用 darwin-skill 模式）。

### 7.5 反事实问题：A/B 是唯一诚实的办法

「委派比不委派好还是坏」需要对照组，单次任务只能走一条路：

- **离线 A/B（P0 验收核心）**：先固定预算上限，再从候选集中选 10 个能在隔离 fixture 内完成、验收命令确定、单次运行时间受控的任务（覆盖低 / 中 / 高耦合；高耦合用例的正确答案应是“不委派”）。委派臂 vs 对照臂，每组 ≥ 3 次重复。对照臂按模式选取——Delegate-Down 对照＝纯专家壳直做；Consult-Up 双对照（纯便宜壳＝质量基线，纯专家壳＝成本上界）。judge 只看匿名化最终产物与验收结果，不看路由、模型名或过程 transcript，且 judge 不得与任一被评臂使用同一模型；再做抽样人工复核，同时记录各臂成本。产出 V1 / V2 的第一份答卷；
- **在线抽样复核（P1）**：从决策日志抽样已委派任务，专家模型事后评审，估计**错派率**（不该委派的委派了）；**漏派率**（该委派的没委派）依赖主脑自报的不完备数据，仅作下界估计（见 7.3）。

### 7.6 预注册失败判据（kill criteria）

1. 离线 A/B 显示委派臂质量低于 V2 非劣边界（对照 −10pp），且收紧上下文契约后仍无法修复 → **收缩委派范围**至仅低耦合任务；
2. Delegate-Down 方向贵模型 token 节省 < 30%，或任一模式返工率 > 20% → V1 不成立，项目价值重新论证（「节省」判定不适用于 Consult-Up，其口径见 V1）；
3. 用户干预率不降反升 → V3 失败：委派决策比人肉路由更烦人。

### 7.7 衡量边界（诚实声明）

- V3 的「心智负担」只有代理指标（干预率）+ 主观体感，无法客观测量；
- 在线的「省了多少钱」永远是基于反事实假设的**估算**，只有离线 A/B 里的是**测量**；
- 小样本下一切结论都是噪声——A/B 每任务 ≥ 3 次重复才有资格下结论。
- 对比表用于定位架构位置，不代表同一成熟度或同一功能范围的横向 benchmark；特别是 P0 原型与成熟网关/harness 的功能数量不可直接比较。
- Codex 执行通道的 OpenAI 账号/订阅政策尚未完成一手尽调；在此之前只验证 CLI 技术合同，不把“风控暴露面最小”外推为 OpenAI 官方认可。

### 7.8 P0 验收清单与「验证先行」次序

**实现次序强制约定：步骤 0 = 验证能力先落地**（测试脚手架 + A/B 任务集 + 盲评流程），执行器与名册在其后实现——没有验证能力之前不写功能代码。

P0 验收清单：

- [x] 确定性测试全绿（执行器包装 / 环境净化 / capability 防递归 / 并行互斥 / 亲和续传 / 项目开关 / 未决 turn 队列 / Hook 凭证 / Stop 异常防重入 / 启动器同名包隔离 / 日志完整性；2026-07-23：48 项）
- [x] 决策日志 schema 落地且每次委派留痕
- [x] Plugin 已完成隔离冷安装与真实用户目录安装；Claude / Codex 均完成同 session 开启、普通 turn、关闭 dogfood。2026-07-23 的真实 Claude 新 session 暴露 `/ai-arrange:on` 未进入 Hook 控制凭证路径且无 pending Stop 重入保护不可达；0.2.4 已统一控制入口与 Stop 防重入出口、固定启动器导入根，并在全新 Claude Haiku session 完成 `/ai-arrange:on → 普通 turn → /ai-arrange:off` E2E
- [ ] 10 任务规模的离线 A/B 盲评报告（含成本对比）

---

## 8. 观察哨（重评触发条件）

| 条件 | 触发后重评什么 |
|------|--------------|
| LiteLLM session affinity 进稳定版 **且** issue 26005（thinking 签名跨 provider）修复 | 把第三方 provider（仅 API key 侧）统一收口到网关，订阅侧永远直连 |
| anthropics/claude-code#44976（原生任务级路由）有官方进展 | 委派注入方式是否可下沉到原生机制 |
| anomalyco/opencode#8456 落地 | 参考其路由 UX 与分类器设计 |
| Anthropic 官方对「订阅 + 网关 + 非 Claude 模型」立场变化 | 整个代理层路线重新打开 |
| Anthropic 对「订阅账号的 headless CLI（`claude -p`）被第三方编排工具程序化驱动」给出明确立场 | 3.2.4 边界注记的合规推断与「风控暴露面最小」措辞 |

---

## 9. 证据索引

**本地仓库**（2026-07-16 实读）：claude-lanes（`bin/c`、`README.md`、`AGENTS.md`、配置文件）；skills-flow（`src/skills_flow/runner.py`、`engine.py`、`cli.py`）；ai-twin（`src/aitwin/twin/bridge.py`、`stop_soul.py`、`plugins/ai-twin/hooks/`）。

**官方文档 / 源码 / issue**：

- Claude Code：<https://code.claude.com/docs/en/sub-agents>、<https://code.claude.com/docs/en/model-config>、<https://code.claude.com/docs/en/llm-gateway>、<https://github.com/anthropics/claude-code/issues/44976>
- claude-code-router：<https://github.com/musistudio/claude-code-router>（v3 routing/providers 文档、releases）
- LiteLLM：<https://docs.litellm.ai/blog/autorouter-v2>、<https://docs.litellm.ai/docs/proxy/auto_routing>、<https://docs.litellm.ai/docs/tutorials/claude_code_max_subscription>、<https://docs.litellm.ai/docs/claude_code_compatibility>、issues [24436](https://github.com/BerriAI/litellm/issues/24436) / [29572](https://github.com/BerriAI/litellm/issues/29572) / [26005](https://github.com/BerriAI/litellm/issues/26005) / [30043](https://github.com/BerriAI/litellm/issues/30043)、PR #33126
- Pi 与 Databricks benchmark：<https://github.com/badlogic/pi-mono>（现 earendil-works/pi）、<https://www.databricks.com/blog/benchmarking-coding-agents-databricks-multi-million-line-codebase>
- Codex：<https://github.com/openai/codex/discussions/7782>、Codex 官方 config / non-interactive 文档
- OpenCode：<https://opencode.ai/docs/agents/>、<https://github.com/anomalyco/opencode/issues/8456>
- Arch-Router：<https://arxiv.org/abs/2506.16655>

**二手来源**：The Register（2026-02-20 Anthropic 政策报道；2026-07-13 benchmark 成本报道）、Datadog Security Labs（LiteLLM 供应链事件）、the-decoder（Databricks GLM 5.2 决策）等，正文中已随事实标注。

（注：§8 观察哨 / §9 证据索引前身编号为 §7 / §8，2026-07-16 插入「§7 价值衡量与验证」后顺延。）
