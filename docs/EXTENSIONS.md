# 诊断技能与本机 MCP 接入

## 可复用排障技能

工作台新建本机任务时可自动匹配技能，或手动指定 `skill_id`。调用 `GET /api/skills` 可查看技能版本、目标和取证步骤。技能直接随包安装，不依赖 MCP。

| ID | 排障重点 |
| --- | --- |
| `availability` | 可用性，区分进程、健康和业务结果 |
| `latency` | 延迟，对比历史样本、当前指标和请求 |
| `pool` | 连接池，核对连接上限与等待队列 |
| `cache` | 缓存，区分主动绕过、降级和回源 |
| `deployment` | 发布，交叉比对变更范围和异常时间 |
| `correctness` | 业务正确性，检查登记的请求与预期断言 |
| `general` | 未匹配专项时执行综合排查 |

`strategy=fixed` 按技能采集，`adaptive` 先检查当前信号，升级调查时再补采。系统跳过未登记的可选来源，遵守工具调用预算。每个技能最多定义 6 个只读步骤，实际执行仍由工作台校验项目、参数和权限。技能无法增加可写工具，也不会加载任意脚本。自动匹配使用项目内置关键词规则，选择偏差时可手动指定。

## 启动可选的 MCP 服务

使用 [MCP 官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk)。从已构建前端的源码仓库执行以下命令，后续运行 uv 时保留所需的 extra。

```sh
uv sync --frozen --extra rag --extra mcp --group dev
.venv/bin/python scripts/interview_demo.py start
.venv/bin/python -I -m incident_desk.extensions call --port 8791 --project route-demo status
.venv/bin/python -I -m incident_desk.extensions call --port 8791 --project route-demo --metrics-port 8791 --metric incidentdesk_worker_ready metric
```

`call` 会启动当前虚拟环境中的标准输入输出（stdio）服务，协商协议、发现并核对工具、执行一次调用，然后关闭子进程。以上两条查询只读，无需模型密钥。工作台和演示进程会保持运行。演示完成后可运行 `.venv/bin/python scripts/interview_demo.py stop`。

向第三方本机 MCP 客户端注册时，将程序指定为项目虚拟环境的 Python 绝对路径。参数逐项传入 `-I`、`-m`、`incident_desk.extensions`、`serve`、`--port`、`8791`、`--project`、`route-demo`。这会启动一个 stdio 服务，不另开监听端口。接入正式工作台时替换为自己的项目 ID 和实际 API 端口。请仅授权可信客户端，它能看到查询和返回的元数据。

### 只读查询

| 工具 | 参数 | 返回范围 |
| --- | --- | --- |
| `status` | 无 | Worker 就绪状态、项目版本、可用索引标记，不代表被诊断服务健康 |
| `run` | `run_id` | 仅限所选项目的本机任务状态、证据计数和是否需要人工核对 |
| `knowledge` | `query` | 已登记项目的当前索引，词法匹配前 5 项以内的内容哈希及行号，原文在工作台查看 |
| `metric` | 无 | 仅绑定 `--metrics-port` 和 `--metric` 时开放，返回一个 Prometheus 样本名对应的序列数和最小、最大值，去除标签 |
| `observation` | 无 | 仅绑定下述本机 MCP 适配器时开放，返回指定数值 |

例如查询已建立索引的正式项目，可执行以下命令。示例使用本机端口 8790 和项目 `inventory`，请替换为已授权环境。隔离面试演示只允许场景相关写请求，因此会拒绝内部经 POST 发起的知识试检索。

```sh
.venv/bin/python -I -m incident_desk.extensions call --port 8790 --project inventory knowledge --query 'connection pool'
```

### 本机第三方数据适配

可将已授权的外部监控源封装成一个本机 MCP 工具。示例假设可信适配器在 `127.0.0.1:9191/mcp` 的无状态 Streamable HTTP 端点，提供无参数的 `read_latency` 工具，返回结构化字段 `latency_ms`。

```sh
.venv/bin/python -I -m incident_desk.extensions call --port 8790 --project inventory \
  --peer-port 9191 --peer-tool read_latency --peer-field latency_ms observation
```

三个参数由进程所有者绑定。仅接收单页工具目录、显式声明 `readOnlyHint=true` 且未声明破坏性的无参工具、JSON 响应和指定的有限数值。适配器应自行管理其数据源凭证，不向本机桥接进程提供密钥。工具注解不构成隔离，接入前须核实适配器的实际行为。本版不提供各监控厂商的账号连接器，不向诊断模型自动注入第三方返回内容。

### 显式授权一次只读诊断

默认隐藏 `diagnose`。仅在进程启动时同时指定 `--allow-diagnosis latency`、`--project-version 1` 和带时区的 `--end 2026-12-13T10:00:00+08:00` 等参数才开放。示例日期和版本需替换为实际值。仅支持正式工作台，先通过 `status` 确认版本。

授权后，客户端可以提交该固定技能、截止时间前 30 分钟、`adaptive`、`read_only`、关闭经验记忆的任务。**提交会创建本机任务，可能触发付费云模型调用。** 诊断仍受项目云端策略和预算控制。同一请求在同一工作台重试会复用原任务。工具自身不接收自由文本、文件、命令、时间、权限或服务名。项目版本变化会拒绝提交。没有审批、重启、配置修改或复位入口。

### 运行边界与验证

- API、Prometheus、外部 MCP 仅允许固定的 IPv4 回环地址和非特权端口。拒绝重定向、环境代理和压缩响应。工作台及指标响应上限 512 KiB，外部 MCP 单次响应 128 KiB，工具投影结果上限 4 KiB。
- 每个 stdio 服务最多并发执行两个工具。单工具限时 6 秒，内置客户端会话限时 18 秒。提交响应超时后应以相同参数重试。
- 关闭 MCP 可直接停止 stdio 客户端或移除工具注册。退出客户端不会撤回已提交的诊断。
- 执行 `.venv/bin/python -m pytest -q tests/test_extension_skills.py tests/test_extension_mcp.py` 验证技能参数、临时工作台、真实 stdio 与独立 MCP 适配器。未安装 mcp extra 时会跳过协议互操作测试。
