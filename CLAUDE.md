# ai-arrange

多模型委派编排层。项目定位、架构与决策依据见 `README.md` 与 `docs/decision-path.md`。

## 关联仓库

- claude-lanes（自研·可写，同机本地仓库）—— 执行通道依赖：委派执行器经 `c N -p` 复用其 provider 池与 headless 调用；lane 配置是专家名册的 provider 事实源。
