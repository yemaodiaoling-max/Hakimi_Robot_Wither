# 架构说明

## 从功能找到源码

安装时的 `core / qq / video / pet` 是用户可以启用的产品功能，见[模块说明](modules.md)。开发时按要修改的行为找源码。一个 QQ 回复会经过多个包。

| 想修改什么 | 从哪里入手 | 交给谁处理下一步 |
|---|---|---|
| 收到的 QQ 协议消息、图片或发送回执 | `hakimi.transport`。官方 QQ 和 OneBot 有各自的适配代码 | 收到的事件交给 `hakimi.bridge`；发送回执由对应通道确认 |
| 是否回复、补充消息能否合并 | `hakimi.bridge` 的调度器和轮次协调器 | 需要生成时交给模型会话 |
| 更换模型、备用通道或会话 | `hakimi.models` | 调用模型网关；需要联网证据时调用 `hakimi.web` |
| 搜索网页、管理搜索额度、记录回答引用的来源 | `hakimi.web`。普通网页读取在 `public_pages.py`，来源记录在 `web_sources.py` | 向调用方返回网页内容、来源或失败原因 |
| 修改本地网关额度或账单 | `hakimi.gateway.ledger`。配置和证书在 `config.py`，HTTP 处理在 `server.py` | 客户端与网关共用 `protocol.py` 的项目标记和预算字段 |
| 在设置页面增加功能 | `hakimi.console.setup_api` 接收 HTTP 参数，`hakimi.setup.settings` 校验和写入实例配置 | 命令行设置也使用同一套配置逻辑 |
| 气泡切分、@提及、引用、发送记录、文件与图片许可、回复额度 | `hakimi.chat`。这些是所有层共用的小函数和状态文件 | 由调用方决定何时发送 |
| 调整记忆、关系、语音或日记 | 存储与检索看 `hakimi.memory`、`hakimi.social`；回复后的印象/关系复盘和人物复盘看 `hakimi.curation`；语音看 `hakimi.voice`；日记看 `hakimi.features.diary_daily` | B 站观看程序在独立的 `bili_companion` 包，Windows 桌宠在 `desktop_pet/` |

例如，遇到同一人连续补充两句话，先看 `bridge/daemon_directed.py` 的追问合并、`bridge/turn_publishing.py` 的排队替换和 `bridge/followup.cpp` 的文本判定。如果回复发出了却没有收到 OneBot 确认，再看 `transport/onebot_websocket.py`。

### 一轮回复经过的文件

README 的[代码地图](../README.md#代码地图一条消息经过哪些文件)画出了同一条路径。QQ 机器人是两个进程，通过 `turn_state.json` 交接：

1. **worker**（`hakimi-worker` → `transport/official_lane.py`）：`official_transport.py` 收到事件 → `bridge/daemon_ingress.py` 判断是否放行 → @/私聊走 `daemon_directed.py`，其余进 `conversation_scheduler.py` 打分 → `daemon_dispatch.py` 调 `TurnCoordinator.publish`（`turn_publishing.py`）排队。
2. **agent**（`hakimi-agent` → `ops/cloud_service.py` 的 `_agent_lane`）：`turn_claims.py` 领取 → `prompt/prompt_context.py` 拼提示词（每轮上下文在 `turn_context.py`；决策模型 `models/turn_decision.apply` 由 `cloud_service` 作为 `decide` 参数传入）→ `models/vertex_turn.py` 跑请求与工具循环，单个工具在 `vertex_session.py` 的 `_tool` 中执行，CLI 工具经 `tools/qq_cli.py` → `qq_cli_calls.py` 分派 → `reply.send` 经 `turn_commit.py` 提交。
3. **worker** 取到已提交的回复，经 `delivery_guard.py` 检查后由通道发出。

每次工具调用都会在 `state/tool_calls.jsonl` 留一行，`hakimi trace` 能把上面三步按时间串起来，见[排查与状态文件地图](diagnostics.md)。

## 分层

![七层代码结构：hakimi 包从 L0 基础到 L6 入口与运维，import 只能指向更低的层](assets/layers.zh.svg)

包按层排列，下层不依赖上层。`hakimi arch` 打印当前分层和规模，`hakimi arch --check` 检查导入方向，`tests/test_architecture.py` 在测试中执行同样的检查。

| 层 | 包 | 负责 |
|---|---|---|
| L6 入口与运维 | `ops` `console` `setup`，以及 `hakimi.config`、`hakimi.modules`、`tools/qq_cli.py`、`tools/qq_cli_calls.py` | systemd 服务入口、巡查修复、信息面板与设置面板、命令行 |
| L5 编排 | `bridge` `transport` `curation` `features` | 轮次调度与协调、QQ 协议通道、记忆整理、日记/QQ 空间/专家求助 |
| L4 模型与检索 | `models` `web` | 模型路由与预算、各模型会话和备用通道；联网搜索与来源记录 |
| L3 提示词 | `prompt` | 把记忆、关系和能力说明组装成一轮提示词 |
| L2 能力 | `tools` `voice` | 画图、数学排版、表情包、B 站解析、语音合成等单项能力 |
| L1 原语与数据 | `chat` `memory` `social` `gateway` | 聊天消息原语、长期记忆、关系网、网关账本 |
| L0 基础 | `core` `persona` `defaults`，以及 `hakimi.paths` | 路径、JSON 读写、时间、密钥、人设文本 |

同一层内的包可以互相使用。`models` 与 `web` 放在同一层，因为会话调用检索工具，检索又用模型做判定和 Google 落地。

少数从下层指向上层的导入在 `hakimi/architecture.py` 的 `EXCEPTIONS` 中逐条写明原因，例如模型会话通过 `bridge.turn_coordinator` 提交回复。新增向上导入会让测试失败；某条例外不再需要时，测试也会提示删除，因此这份清单只会变短。目前 `hakimi arch --check` 报告 0 条未登记的向上依赖。

需要上层能力时，优先把它**作为参数传进来**，而不是在下层 import 上层。例如提示词层（L3）要调用决策模型（L4），由入口 `ops/cloud_service.py` 把 `turn_decision.apply` 作为 `decide=` 传给 `render_prompt`；不传时提示词层就不做决策。

新代码放在它所依赖的最高层：只读写消息格式和状态文件的放 `chat`，需要调用模型的记忆逻辑放 `curation`，需要调度轮次的放 `bridge`。

## 代码与数据分离

| 位置 | 内容 |
|---|---|
| `/opt/hakimi/app` | 代码：本仓库的 git 检出，以可编辑方式安装进 `/opt/hakimi/venv` 和语义向量服务的 venv |
| `/opt/hakimi/data`（**root**） | 运维数据：根配置、`state/`（Terra 巡查、Vertex 会话、Codex 求助、日记…）、旧记忆 `memory.md` |
| `…/official_test_runtime`（**runtime**） | 机器人通道数据：运行配置、记忆库 `state/memory.sqlite3`、发送记录、表情包 |

目录名 `official_test_runtime` 是历史名称，它就是正式运行目录。

各状态文件记录什么、排查从哪里看，见[排查与状态文件地图](diagnostics.md)。线上出问题先运行 `hakimi trace`。

`hakimi.paths` 统一回答“东西在哪”：

- `paths.root()`：`HAKIMI_ROOT`，未设置时源码检出目录自身充当 root（开发和测试）。
- `paths.runtime()`：`<root>/official_test_runtime`。
- `paths.base()`：**当前进程**的数据目录，由 `HAKIMI_BASE` 指定。机器人通道（agent、worker、面板、向量服务）是 runtime，运维服务（巡查、Codex 求助、日记）是 root。
- `paths.persona(name, base)`：风格文件，实例目录里有同名文件就用实例的，否则用包内的。
- `paths.venv_bin()/dsh_bin()/codex_executable()/gateway_dir()`：外部工具位置（`HAKIMI_OPT`、`HAKIMI_GATEWAY_DIR` 可改）。

重构前，每个模块用 `Path(__file__).parent` 找数据，同一份代码在根目录和运行目录各复制一份，靠“副本在哪”区分。现在只有一份代码，由环境变量说明数据目录。

## 历史入口文件

有些调用方按路径执行脚本，这些位置保留着由 `hakimi.ops.shims` 生成的几行转发文件：

- `runtime/qq_cli.py`、`root/qq_cli.py`：模型执行 `python qq_cli.py call …` 调工具；
- `root/cloud_activity.py`、`root/cloud_supervisor.py`：本地 Windows 的 `cloud.cmd` 和 `pull_cloud_status.py` 经 SSH 调用。

转发文件会把数据目录固定为自己所在目录（与原来的代码副本一致），然后运行包内模块。不要手改，执行 `hakimi shims` 重新生成。

## 旧模块名

新代码从实际所属包导入。历史脚本仍可使用 `import memory_store`；搬迁过的模块原有导入路径（如 `hakimi.models.vertex_web`、`hakimi.bridge.reply_format`、`hakimi.memory.personal_review`）也可继续使用，完整对照表见 `hakimi._legacy.MODULE_ALIASES`。`hakimi._legacy` 将这些路径按需解析到同一个模块对象，因此缓存、测试替换和配置状态可以共享。旧路径只用于导入，`python -m` 需要使用当前路径。

`paths.source_file('vertex_web.py')` 可按旧文件名找到当前实现。旧的网页工作进程也保留可执行入口 `python -m hakimi.models.web_fetch_worker`。

## 大文件的拆分

单个源文件的目标是 30 KB 以内、只做一件事。拆分遵循三条规则：

- **只搬不改**：搬走的函数和方法与原来逐个比对语法树，逻辑不变。
- **原导入路径不变**：原文件重新导出搬走的名字，`from hakimi.bridge.turn_coordinator import TurnCoordinator` 之类的写法继续可用；大类拆成混入类（mixin），类本身仍定义在原文件里。
- **被测试替换的名字留在原处**：测试常用 `patch.object(模块, "名字")` 替换模块里的全局名，读这些名字的函数留在原模块，否则替换会失效。

主要模块按下表分工。

| 原文件 | 拆成 |
|---|---|
| `bridge/bridge_daemon.py` | 装配与 `main()` 留在原文件；`daemon_onebot`（OneBot 收发）、`daemon_engine` 与 `daemon_engine_attention`（会话引擎、学习注意力、回复记账）、`daemon_directed`（@/私聊与追问合并）、`daemon_dispatch`（唤醒与派发）、`daemon_ingress`（入站事件）、`daemon_proactive`（冷场与主动发言）、`daemon_upkeep`（复盘循环、清理、心跳） |
| `bridge/turn_coordinator.py` | 锁、检查点、轮次事件日志留在原文件；`turn_schema`、`turn_sources`、`turn_quotas`、`turn_publishing`、`turn_claims`、`turn_owner_activity`、`turn_commit` |
| `bridge/conversation_scheduler.py` | `scheduler_features`（文本特征）、`scheduler_state`（会话状态与检查点）、`scheduler_scoring`（打分）、`scheduler_lifecycle`（窗口与结果） |
| `models/vertex_session.py` | `vertex_turn`（一轮的请求与工具循环）、`vertex_declarations`（工具声明）；单个工具的执行 `_tool` 留在原文件 |
| `models/vertex_route.py` | `vertex_budget_schema`（预算文档校验）、`vertex_route_state`（路由状态与主通道闸门）、`vertex_route_errors` |
| `prompt/prompt_context.py`（第二次） | `turn_context`（每轮上下文）、`turn_guidance`（风格与场景提示）、`context_memory`、`speaker_voice`、`turn_lease`；两个渲染函数留在原文件 |
| `tools/qq_cli.py` | `qq_cli_calls`（`call` 子命令分派）、`image_validation`（图片与路径校验） |
| `curation/impression_events.py` | `impression_jobs`（任务发现与证据包）、`impression_scoring`（评分与好感）；`review_restore`（复盘上下文还原，原在 `ops/recover_reviews`）；`review_backfill` 从 `memory` 移到 `curation` |
| `bili_companion` 的 `runtime/watcher.py` | `watcher_state`、`watcher_errors`、`watcher_budget`、`watcher_videos`、`watcher_capture` |
| `bili_companion` 的 `cognition/live.py` | `live_danmaku`、`live_results`、`live_calls`、`live_observe` |
| `bili_companion` 的 `runtime/qq_request.py`、`cognition/routing.py` | `qq_request_store / media / summary / diagnostics`；`route_engine`、`route_lanes` |
| `official_transport.py` | `chat.official_base`（错误、常量）、`official_routes`（路由库）、`official_api`（HTTP）、适配器本体 |
| `identity_links.py` | `identity_base / store / old_catalog / new_catalog / edit / legacy` |
| `memory_store.py` | `store_base`（表结构、工具函数），以及混入类 `store_write / store_embeddings / store_maintenance / store_retrieval / store_read` |
| `memory_social.py` | `social_base / social_schema / social_fields / social_record / social_repair / social_query / interaction_familiarity / social_seed` |
| `memory_graph.py` | `graph_index`（写入索引），查询留在原文件 |
| `memory_console.py` | `console_db / console_auth / payloads_memory / payloads_social / payloads_identity`，HTTP 服务留在原文件 |
| `personal_review.py` | `review_state / review_select` |
| `fallback_supervisor.py` | `fallback_prompt / fallback_commit / fallback_memory` |
| `prompt_context.py` | `core.jsonio`、`prompt.group_profiles` |

记忆的写入方向：`memory_store` → `graph_index`、`social_schema`（建表、写入时索引）。关系评分和图谱查询在上层，通过 `store()` 工厂使用存储。

OneBot 的消息格式、图片缓存和 WebSocket 收发分别在 `transport/onebot_media.py`、`transport/onebot_websocket.py`。`bridge/bridge_daemon.py` 持有运行中的会话和连接状态，向适配器传入所需队列及回调。

**`bridge_daemon` 的分片文件是特例。** 守护进程的函数共用一组模块级状态（`engine`、`BASE_DIR`、各种队列），测试也直接替换这些全局名。所以 `daemon_*.py` 不是独立模块，而是由 `bridge_daemon._load_parts()` 在 `bridge_daemon` 自己的命名空间里执行的分片：函数的全局变量仍然是 `bridge_daemon` 的，报错堆栈和 `inspect.getsource` 指向分片文件的真实行号。分片不能单独 import，开头的注释说明了这一点。以后若要改成普通模块，需要先把这组全局状态收进一个对象。

拆出来的新文件在 `ops/cloud_supervisor.py`、`features/codex_help_runner.py` 的故障证据白名单里；`paths.source_file()` 按文件名在各包里查找，也能找到它们。

## 提示词与人设

全部在 `src/hakimi/persona/`，代码只按文件名读取（`persona.text(name)`），文本逐字使用。详见该目录的 README。

## 进程

| systemd 单元 | 命令 | 数据目录 |
|---|---|---|
| hakimi-worker | `python -m hakimi.ops.cloud_service worker` → `hakimi.transport.official_lane` | runtime |
| hakimi-agent | `python -m hakimi.ops.cloud_service agent`（Gemini 主回复） | runtime |
| hakimi-help | `… cloud_service help` → `hakimi.features.codex_help_service` | root |
| hakimi-diary（定时 22:30） | `… cloud_service diary` → `hakimi.features.diary_daily` | root |
| hakimi-terra-watch（每 5 分钟） | `python -m hakimi.ops.cloud_supervisor` | root |
| hakimi-memory-console | `python -m hakimi.console.memory_console`，端口 18768 | runtime |
| hakimi-memory-embedding | 向量服务 venv 下 `python -m hakimi.memory.memory_embedding_service` | runtime |

`hakimi-gcp-gateway`（Vertex 网关）和 `hakimi-keyring` 不在本仓库内。

## 按用户限制回复成本

`chat/user_reply_quota.py` 提供纯本地的滚动窗口计数：同一 `user_id` 在任意30分钟内最多7轮，群聊和私聊共用，Gemini和DSH共用。不同通道若给出不同身份ID，仅能按实际可识别的ID计数。

`TurnCoordinator.publish` 在创建模型任务前检查；领取任务和提交回复再次检查，工具指定 `reply_to` 时以实际可见消息作者为准。一个提交的回复轮次无论拆成多少气泡、图片或文件都只计一次；静默、内省和未提交的失败不占次数。没有指向用户的冷场话题不占某个用户的额度。

计数保存在实例 `state/turn_state.json` 的 `user_reply_history`，沿用协调器跨进程锁、提交意图及恢复机制，重启不会清零。成功写入发送队列即占用次数（发送失败也保留该次额度，避免重试超量）；到期逐条释放。首次升级从最近发送队列的有界尾部导入可识别的用户记录。达到限额时静默停止该机会，不发额外的限额提醒。

常量为 `WINDOW_SECONDS=1800`、`MAX_REPLIES=7`。无需额外依赖、环境变量或配置。通过现有 `python tests/run_tests.py test_user_reply_quota` 运行离线回归，兼容普通检出、可编辑安装和wheel包。
