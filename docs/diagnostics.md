# 排查与状态文件地图

线上出问题时，**先运行 `hakimi trace`**，再按下表去看单个文件。

## hakimi trace

只读命令，把下面各处的记录按时间合成一条时间线，每行前面标出来源：

```bash
# 在部署根目录下，带上 worker 单元的环境变量
for kv in $(systemctl --user show hakimi-worker -p Environment --value); do export "$kv"; done
hakimi trace --at "2026-12-06 18:48" --window 10m --tz UTC   # 某个时刻前后 10 分钟
hakimi trace --trigger <trigger_id>                           # 某一轮（可用 8 位以上前缀）
hakimi trace --at 1796582921 --only tool,companion --json     # 只看部分来源，机器可读
```

- `--at` 按本地时间解析，也接受 Unix 时间戳。worker 单元设置了 `TZ`，与系统时钟（journalctl）可能不同，用 `--tz UTC` 等写明时区；输出头部会注明所用时区。
- `--window` 是 `--at` 前后的范围（`90s`、`10m`、`1h`，默认 10m）。
- `--trigger` 先找带这个 trigger_id 的记录，再按路由记录中的请求 ID 关联网关回执，按工具诊断中的 `request` 关联视频伙伴的请求；同一时间段内别的轮次的记录不显示。
- `--only` / `--skip` 按来源名前缀筛选，例如 `--skip scheduler,gateway`。
- 目录默认取 `hakimi.paths`（`HAKIMI_ROOT`、`HAKIMI_RUNTIME`、`HAKIMI_GATEWAY_DIR`），可用 `--root`（`--base`）、`--runtime`、`--gateway`、`--companion-state` 覆盖。找不到的来源只打印一行 `skip`。
- 只输出元数据：时间、工具与模型名、状态、错误码、通道、耗时、token 数、请求 ID 前缀。不输出消息正文、提示词、工具参数、链接、成员号或群号。

## 状态文件地图

`root` 是部署根目录，`runtime` 是 `<root>/official_test_runtime`（历史名称，**它就是正式运行目录**）。机器人通道进程（agent、worker）的轮次、工具和发送记录写在 runtime；模型路由、Vertex 会话、提供方健康状态以及运维服务（巡查、Codex 求助、日记）写在 `root/state`。`tool`、`turn`、`routing`、`lifecycle` 两处都会读取，root 下的记录标成 `root:<来源>`（例如 `root:routing`）。

| trace 来源 | 文件 | 内容 |
|---|---|---|
| `tool` | `runtime/state/tool_calls.jsonl` | Vertex 会话的每次模型工具调用一行（由工具循环写，经 `qq_cli.py` 执行的工具不再另写）：工具名、`ok/error/timeout`、短错误码、耗时、trigger_id、通道和模型、工具的 `diagnostics`。备用通道、语音、画图、数学排版另有各自的结果行 |
| `turn` | `runtime/state/turn_events.jsonl` | 每轮的创建、领取、完成时间，回复方（gemini/dsh）与结果 |
| `lifecycle` | `runtime/state/message_lifecycle.jsonl` | 消息从入队、复核、上下文就绪到发布给模型的各阶段 |
| `root:routing` | `root/state/task_model_routing.jsonl` | 每轮选定的模型、原因，以及实际请求（请求 ID、模型、token 数、错误码） |
| `gateway` | `<gateway 目录>/gateway_receipts.jsonl` | 本地模型网关的每次上游请求：请求 ID、模型、方法、HTTP 状态、耗时、token 数 |
| `decision` | `runtime/state/decision_calls.jsonl` | 是否回复的判定模型调用 |
| `scheduler` | `runtime/state/conversation_decisions.jsonl` | 会话调度打分（较密集，可 `--skip scheduler`） |
| `dsh_judge` | `runtime/state/dsh_text_judge_timing.jsonl` | 备用通道文字判定的耗时与结果 |
| `connection` | `runtime/state/official_connection_events.jsonl` | 官方 QQ 连接的上线、断线 |
| `memory` | `runtime/state/memory_usage.jsonl` | 记忆工具调用结果 |
| `file_send` | `runtime/state/file_send_errors.jsonl` | 文件发送失败的阶段与错误码 |
| `fallback` | `runtime/state/fallback_status.json` | 备用通道最近一次开始、结束与错误码（快照） |
| `takeover` | `root/state/provider_health.sqlite3` 的 `takeovers` 表 | 主模型超时后由备用通道接管的轮次 |
| `session` | `root/state/gemini_session*.json` | Vertex 会话快照：状态、模型、最后错误（快照） |
| `companion.request` / `companion.call` | 视频伙伴 `state_dir/qq_requests.sqlite3`（`qq_requests`、`qq_model_calls` 等表） | QQ 看视频请求的状态与结果码；每次看视频模型调用的模型、用途、HTTP 状态、上游错误码、线路 |

视频伙伴的 `state_dir` 来自 `video_tools_config.json` 的 `companion_config` 指向的观看配置，与 `tools/bilibili_video.py` 使用同一设置。

trace 不读取的文件：`turn_state.json`（当前轮次与发送状态）、`outbox.jsonl` / `sent_messages.jsonl`（发送记录，含正文）、`chat_history.jsonl`、`memory.sqlite3`、日记与复盘文件。这些含聊天内容，排查时只在确有必要时查看。

## 工具的带外诊断

进程内工具可以在返回值里加 `_diagnostics`（字典）。Vertex 工具循环在压缩结果之前把它取出，只写进 `tool_calls.jsonl` 的 `diagnostics` 字段，模型看不到。写入前只保留标识符形式的字符串、整数、布尔值和短列表，总长约 1 KB。经 `qq_cli.py` 子进程执行的工具不走这条路。

`video.watch` / `video.watch_miniapp` 的诊断：

- `stage`：`prepare` 失败的位置，`deadline_before_start`、`takeover`、`share_resolve`、`spawn`、`timeout`、`timeout_partial`、`nonzero_exit`（附 `exit_code`）、`oversize_stdout`、`invalid_result`。
- `request`：视频伙伴请求 ID 的前 12 位，trace 用它关联 `companion.*` 记录。
- `status`、`error`、`feedback_status`、`feedback_error`、`feedback_model`：结果中已有的状态码。
- 视频伙伴结果顶层可选的 `diagnostics`（`stage`、`http_status`、`provider_code`、`account`、`profile`、`failovers`、`model_request_ids`）原样并入；与 `stage` 冲突时改名为 `companion_stage`。
