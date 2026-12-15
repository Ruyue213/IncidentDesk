# IncidentDesk

[English](README.md) · [参与贡献](CONTRIBUTING.md) · [安全边界](SECURITY.md) · [路线与发布门槛](ROADMAP.md)

**面向本机服务的性能与可用性诊断 Agent：结论有可核对证据，操作需人工批准。**

IncidentDesk 连接你授权的本机服务，采集有边界的日志、健康状态、Prometheus 指标、源码与项目文档，形成可以打开引用核对的诊断报告。重启与配置修改先展示冻结的命令或差异，批准后再执行；关闭页面或重启应用后，任务、审批与回执仍可恢复。

**当前定位：本机工程 Beta。** 支持同一操作系统用户、同一台电脑，网页只监听 `127.0.0.1`；已验证的模型适配器是 DeepSeek。本版本面向本地进程服务开发者，远程服务器、Docker/Kubernetes 管理以及多人生产部署不在支持范围。引用校验说明证据来源可核对，不能证明模型的因果判断一定正确。

## 新版诊断工作台

[操作手册与三轮实测](docs/release/adaptive-investigations.md) · [合成案例回归](evals/policy-v1/README.md) · [检索实测](docs/release/adaptive-retrieval-v3.md) · [技能与 MCP](docs/EXTENSIONS.md)

新任务默认使用自适应诊断，先并行核对当前健康、进程和登记业务请求。排查历史问题、性能回归或互相矛盾的观测时，会按技能补充取证。可切换到固定采集或自主 Agent 做对照。**默认只读**，需要申请变更时在创建任务时勾选「允许提出处置申请」。

在「根因验证」中可以按假设查看支持证据、反证、未匹配的细节和下一步检查。「评测中心」能回放持久事件、核对复验和人工判断，并独立运行合成回归。回放不会重新请求模型或执行操作。

## v0.6.0 记忆中心

在真实本机项目中确认诊断、引用最新通过的业务复验后，打开 **记忆中心** 审核自动草稿。新任务勾选 **参考已审核经验** 后才会召回，实验性排序默认关闭。可逐条核对来源、反馈作用、隔离冲突和撤销旧经验。

在合成时间保留集的 20 个有匹配问题上，平均 Recall@3 从 62.5% 升至 95%。另 12 个不应召回的问题中，误召从 3 个降至 2 个。独立的 16 次 DeepSeek 诊断对照未证明根因准确率提升。

[使用与限制](docs/release/memory-engineering.md) · [词法基准](docs/release/memory-benchmark.md) · [本地 E5 对照](docs/release/memory-dense.md) · [真实模型对照](docs/release/memory-trials.md)

![RouteLab 隔离演示中诊断快照与复验结果分开展示](docs/release/investigation-board.png)

## 安装与首次使用

需要 **Python 3.12**、macOS 或 Linux 和 `ps`；暂不支持 Windows。发布 wheel 包含网页资源与明确标注的合成案例，安装用户无需 Node.js。

按下方源码命令构建 v0.6.0 安装包并导出 `incidentdesk-constraints.txt`，也可使用同版本发布的对应文件。将两者放在同一目录后在独立环境安装：

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --constraint ./incidentdesk-constraints.txt ./incident_desk-0.6.0-py3-none-any.whl
incidentdesk doctor
incidentdesk serve
```

打开 [本机工作台](http://127.0.0.1:8787)。`serve` 启动 API 与 worker，Ctrl+C 停止；需要后台运行时使用 `incidentdesk start`，查看与停止分别使用 `incidentdesk status`、`incidentdesk stop`。可以通过 `--port 8790` 更换本机端口。仅打开页面不会调用模型。

无需凭证的安装检查可以运行 `incidentdesk serve --offline`。这里使用的是**固定测试脚本模型**，只验证合成案例与执行流程，不是本地大模型推理，不能用它诊断真实项目。

### 诊断自己的服务

1. 打开“项目与模型设置”，登记项目目录、允许读取的日志相对路径和本地健康／指标端点，使用采集检查确认各数据源是否可用。
2. 填写 DeepSeek API 地址、模型标识和 Key，选择推理选项与费用上限。保存配置不等于连接成功；显式执行的工具调用连接测试会计费。
3. 创建“真实本机项目”任务，说明异常现象、受影响的业务请求及时间窗。打开报告引用，对照实际快照判断模型解释是否成立。
4. 对同一项目登记版本的已完成任务继续追问。系统创建关联任务并重新采集证据。项目配置变更后请新建任务，旧证据不会自动发送到新版本。
5. 如需托管启动／重启，先登记程序与参数数组；如需编辑配置，先登记允许修改的文本文件。操作展示具体命令／差异，批准绑定该次冻结方案，执行前再次复核。

启动命令是操作者登记的参数数组，例如 `["/absolute/project/bin/server", "--port", "18080"]`，模型不能自行生成任意 shell 命令执行。已有外部进程可以只读诊断，不会按进程名接管或终止。托管能力针对直接启动的单进程服务，暂不支持 supervisor/reloader 进程树管理。

[本机 API 文档](http://127.0.0.1:8787/docs) 提供完整项目登记、知识库、历史观测与任务契约。健康端点恢复不能独立证明业务恢复；有条件时应登记有边界的只读业务探针。

## 项目知识库与混合检索

知识来源限定在已登记项目和明确选择的 Markdown／文本路径。每次索引形成不可变版本，记录来源摘要、行号、片段身份与 embedding 指纹；诊断任务冻结所选版本，重建索引不会替换在途任务使用的来源。

支持词法 BM25、本地向量余弦检索与 RRF 融合。可选 embedding 为 `intfloat/multilingual-e5-small`，固定 revision `fd1525a9fd15316a2d503bf26ab031a61d056e98`，使用 384 维归一化向量和 E5 query／passage 前缀。推理不会临时联网下载模型，需要明确安装：

```sh
python -m pip install --constraint ./incidentdesk-constraints.txt './incident_desk-0.6.0-py3-none-any.whl[rag]'
incidentdesk embeddings status
incidentdesk embeddings download
```

可选依赖会安装 PyTorch 与 sentence-transformers；下载命令获取约 470 MB 的公开模型文件，模型遵循其上游许可证。本地 embedding 不代表诊断完全离线：检索到并选入上下文的片段仍可能发送给云端 LLM。

在项目设置中登记 `knowledge_paths` 与 `retrieval_mode`，保存后通过知识面板明确建立索引、试检索；也可以调用 `POST /api/projects/{id}/knowledge/index` 和 `/knowledge/search`。面板还提供历史采样与固定业务探针检查。这些操作不消耗 LLM 调用。缺少本地模型时会明确报告降级，不能将词法结果标称为已启用混合检索。这是面向项目文档的有界索引，并非企业级海量文档搜索平台。

默认每路保留 50 个候选，融合后取 20 个，多样性筛选后返回最多 5 个片段。可在项目设置中分别修改。新任务会冻结配置、模型版本与索引版本。保存项目的新版本后，用知识面板更新索引。安装 `rag` 依赖后，可明确下载本地多语言 Cross-Encoder：

```sh
incidentdesk reranker status
incidentdesk reranker download
```

在项目设置启用重排后，模型对问题和每个候选片段联合打分。缺模型、资源繁忙或超时会回退到原排名。任务内可查看排序、分数、耗时和降级原因。评测使用[冻结的新语料与验收协议](evals/retrieval-v2/README.md)。

本机 worker 默认可同时处理两个任务，启动前可通过 `INCIDENT_DESK_WORKER_CONCURRENCY` 设置为 1–8。工作台显示执行、排队和待审批数量。同一项目的已批准修改仍串行执行。

API 和命令行默认接收最多 100 个排队任务，可通过提交进程的 `INCIDENT_DESK_MAX_QUEUED_RUNS` 配置。队列满时新请求收到带 `Retry-After` 的 HTTP 429，原请求标识仍可取回已接收任务。回环 `/metrics` 提供队列计数、容量和 worker 就绪状态。备份可离线校验完整性和同版本恢复兼容性。

向量检索从 SQLite 批量读取二进制向量，有 NumPy 时用矩阵运算精确打分。旧 JSON 缓存继续可读。对未变更的知识显式重建索引，可复用原有向量准备二进制数据。

真实项目任务结束后，可在“人工核对与业务结果”中执行固定只读检查。结果会保存为当前任务的引用证据，可据此分别记录诊断结论与业务恢复。页面可下载包含标注覆盖率和恢复尝试分母的本机统计。项目设置还可限制云端来源、禁止云诊断、关闭源码读取或补充脱敏字词。

## 工程闭环及边界

| 关注点 | 当前机制 | 实际边界 |
| --- | --- | --- |
| 证据 | 版本化快照、引用原文校验、项目知识索引版本 | 保留缺失信息与因果不确定性 |
| 时间 | 有界采集健康／指标历史，报告时间窗覆盖情况 | 开始采集前的历史无法补建 |
| 执行 | 持久任务队列、独立 worker、检查点恢复、事件游标 | 当前只有本机单用户、单 worker |
| 副作用 | 冻结预览、审批摘要、目标／文件复核、执行回执 | 外部操作中断后可能结果未知，不盲目重放 |
| 验证 | 进程身份、端口／健康检查、可选只读业务探针 | 仅覆盖已登记业务请求 |
| 费用 | 持久费用预留、单任务上限、固定模型／价格版本 | 本地估算不能替代供应商账单 |
| 交付 | 包内网页资源、安装后 CLI、独立环境发布检查 | 需要 Python 环境，暂非签名桌面安装器 |

核心技术包括 Python、FastAPI/Pydantic、Deep Agents/LangGraph、SQLite WAL／检查点／FTS5、本地 E5 embedding、React/TypeScript/Vite 和 SSE。工具范围与审批由模型外的代码执行；增加 Agent 数量本身不能提高可靠性。

## 数据位置、安全与维护

安装版在 macOS 默认使用 `~/Library/Application Support/IncidentDesk`，Linux 使用 `${XDG_STATE_HOME:-~/.local/state}/incidentdesk`。可通过 `INCIDENT_DESK_HOME=/absolute/private/path` 指定私有目录。源码版保留仓库原有 `.local` 与 `.env`；从其他目录启动不会自动发现该目录的 `.env`，也不会向安装包目录写业务状态。

API Key 位于后端版本化私有文件，仅使用操作系统用户权限保护，未加密。报告、检查点、项目位置和备份可能包含敏感信息，规则脱敏也可能遗漏业务隐私。接入真实数据前请阅读 [安全边界](SECURITY.md)。

```sh
incidentdesk stop
incidentdesk backup --archive /absolute/private-backups/incidentdesk.zip
incidentdesk verify-backup --archive /absolute/private-backups/incidentdesk.zip
incidentdesk restore --archive /absolute/private-backups/incidentdesk.zip
incidentdesk start
```

恢复前还需停止平台托管服务。备份保留凭证与数据库，排除运行时进程所有权和已下载的 embedding 权重，要求应用版本一致。目标非空时需显式 `--replace`，系统先保存旧状态备份；外部项目文件需要另外备份。恢复后如需向量检索，应重新明确下载固定版本模型。备份未加密、未签名，必须私密保存。

## 面试演示（源码版）

首次准备只需完成下节前三条命令，安装项目依赖并构建网页。macOS 双击仓库里的 [启动面试演示.command](启动面试演示.command)。也可以在 macOS 或 Linux 运行 `.venv/bin/python scripts/interview_demo.py start`，打开 [本机演示](http://127.0.0.1:8791)。重复启动会保留当前进度。

1. 点击 **开始诊断**。RouteLab 健康检查返回 HTTP 200，同节点距离实际为 1，预期为 0。
2. 点击 **业务探针**、**服务配置** 和 **排障手册** 核对快照。可在 **检索审计** 查看本轮召回、排序和耗时，然后切回 **诊断与处置**。
3. 检查 `route.json` 的差异和冻结摘要。选择 **批准并执行此操作**，查看写入回执。若选择 **拒绝执行**，配置保持原样，复验仍会失败。
4. 点击 **运行只读业务检查并保存证据**。距离回到 0 后，点击 **根据检查结果填写核对**，审阅依据并 **保存人工核对**。刷新页面可查看保存的记录。
5. 打开 **根因验证** 核实取证时的业务故障，再到 **评测中心** 回放审批、核对复验结果并运行离线评测。离线演示不保存跨任务经验。
6. 右上角 **复位演示** 会丢弃当前临时任务和操作记录，恢复初始故障。运行 `.venv/bin/python scripts/interview_demo.py stop` 可停止并清理会话。若 8791 正运行旧版演示，macOS 一键入口会保留旧会话并在 8792 启动新版，停止新版时加 `--port 8792`。

演示使用独立的本机 HTTP 服务、临时配置和数据库。离线脚本模型驱动工具调用，审批、文件写入和业务查询实际执行。无需 API Key，不连接个人项目。若已安装本地检索模型，将复用模型文件。启动时加 `--lexical` 可只用 BM25。演示结果用于验证流程，不代表云模型的诊断准确率。

安装 Chrome 后可运行 `node scripts/interview_acceptance.mjs`。它会在另一个临时端口完成拒绝和批准两条路径，校验复验结果、刷新恢复和复位，结束后关闭测试进程。加 `--lexical` 可单独验证无向量模型场景。

## 从源码运行与验证

```sh
uv sync --frozen --extra rag --group dev
npm ci --prefix frontend
npm run build --prefix frontend
uv run --frozen --extra rag incidentdesk doctor
uv run --frozen --extra rag incidentdesk serve
```

需要 embedding 时，每次源码 `uv run` 都保留 `--extra rag`：uv 会同步所选依赖，省略可能卸载未选择的可选包。仅使用词法检索时，可一致省略该 extra，也无需下载模型。

```sh
uv run --frozen --extra rag ruff check .
uv run --frozen --extra rag ruff format --check .
uv run --frozen --extra rag pytest -q
npm test --prefix frontend
uv build --out-dir dist
uv export --frozen --all-extras --no-dev --no-emit-project --no-hashes --output-file dist/incidentdesk-constraints.txt
uv run --frozen --extra rag python scripts/check_release.py --wheel dist/incident_desk-0.6.0-py3-none-any.whl --constraints dist/incidentdesk-constraints.txt
```

发布检查在全新虚拟环境与无关工作目录安装 wheel，验证包内网页和静态资源、登记合成项目、完成脚本模型任务，再验证停止与备份／恢复；不调用供应商，不操作已有真实服务。CI 在 Linux 与 macOS 执行无需真实模型的检查。真实付费模型与具体目标服务集成需要另行显式验证；仅编写了 CI 文件不能视为对应平台已经验收。

## 贡献与产品方向

项目聚焦本机服务开发者的可复现排障和审批操作闭环。当前没有生产诊断准确率、自动修复成功率、完整离线推理或所有兼容接口通用性的承诺；其他供应商需要独立的工具回合与 usage 验证。

欢迎提供最小合成故障复现、可衡量的检索对比、有边界业务探针的服务适配器，以及操作中断后的恢复测试。具体门槛见 [路线图](ROADMAP.md)，提交方式见 [贡献说明](CONTRIBUTING.md)。

Apache-2.0；[第三方依赖、模型和网页资源](THIRD_PARTY_NOTICES.md) 保留各自许可证与声明。

## 验证材料

参见[工程验收记录](docs/release/verification.md)、[冻结检索对照](evals/retrieval/README.md)和[产品支持边界](docs/PRODUCT.md)。公开结果区分脚本模型、真实组件与真实云模型，不将小型检索基准当作业务诊断准确率。
