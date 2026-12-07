# Hakimi

[简体中文](README.md) · **English**

A cat-like AI companion that lives in your QQ groups, on Bilibili, and on your Windows desktop. All three embodiments share **one memory core**: conversations in QQ groups, videos watched on Bilibili, and hours spent on your desktop become memories of the same Hakimi, surfacing naturally whenever a matching topic comes up.

- ⚡ **Runs out of the box with one API key—or splits roles across many**: enter **one single API key** (Google Gemini, Gemini-compatible, or any OpenAI-compatible endpoint) for the full core experience; hot-backup routes, fallback responders, post-reply reviews, heuristic/LLM judges, search pre-routing, and ops supervision are all disabled by default or reuse the main gateway, and can each be pointed at independent APIs or CLIs.
- 🐱 **A timing-aware group companion**: replies immediately to @-mentions and DMs, answering a burst of follow-ups from one person once (optional C++17 native classifier); unpacks nested forwarded messages and auto-quotes across intervening chat; reads context before joining group banter, sparks topics when quiet, and yields when busy.
- 🧠 **Layered memory core & tiered forgetting**: verbatim storage + SQLite FTS5 + optional exact local dense retrieval (`bge-small-zh-v1.5`), strict per-group isolation, per-person notebooks & social graph, async post-reply curation, nightly illustrated private diary, and tiered physical pruning for aging Bilibili episodes.
- 📺 **Watches Bilibili autonomously & bridges into QQ/pet**: picks recommended videos by interest and monitors a priority live room; shows the model frames at their real timestamps alongside the original audio and a local transcript; exports SHA-256-verified autobiography snapshots recalled only when QQ topics genuinely match (**zero extra tokens on unrelated QQ chat**), plus live presence status synced to desktop pet and gated QQ queries.
- 🖥️ **Desktop pet**: sits on your Windows desktop, comments on your screen (Antigravity mode supports 5s 5-frame screen peeks with dual-source WASAPI system/mic audio capture), chats by voice, operates your PC after explicit confirmation, reads live Bilibili status, and supports fixed-file shift handoffs for low-cost long-running sessions.
- 📰 **A daily Hakimi report** (optional): every morning it compiles public tech and AI news into A4 pages and sends them as images when someone in QQ asks.
- 🔐 **Your keys stay on your server**: every primary model request goes through a local HTTPS gateway with one cost ledger and an optional monthly spending cap; auxiliary API keys and Bilibili cookies are stored separately and encrypted.

> The bot speaks Chinese and its default persona is written in Chinese; the persona files are plain text you can rewrite in any language.

## Contents

- [Modules](#modules) · [Architecture](#architecture) · [Code map](#code-map-which-files-a-message-passes-through) · [When something goes wrong](#when-something-goes-wrong) · [Single-API Default and Independent Auxiliaries](#single-api-default-and-independent-auxiliaries) · [Features](#features)
- [Quick start (Linux server)](#quick-start-linux-server) · [Desktop pet (Windows)](#desktop-pet-windows)
- [Persona and identity](#persona-and-identity) · [Commands](#commands) · [Updating](#updating)
- [Data and privacy](#data-and-privacy) · [Development and tests](#development-and-tests) · [Documentation](#documentation) · [License](#license)

## Modules

One required **memory core** plus three optional modules, in any combination: install one, two, or all of them. A module that is not enabled never starts and does not affect the others.

| Module | What it does | Runs on |
|---|---|---|
| **Memory core** `core` (required) | Long-term memory (SQLite + FTS5, optional `bge-small-zh-v1.5` semantic search), social graph & affinity, async curation & diary, info/setup console, local HTTPS model gateway | Linux server (also runs on Windows) |
| **QQ bot** `qq` | Official QQ bot channel (plus OneBot adapter): group/private chat, follow-up merging, nested forward unpacking, cold-group topics, traceable web search (`[W1]`), stickers, formula rendering, image/GIF/video understanding, optional AI drawing & local CPU voice, nightly diary, optional daily report | Same as above |
| **Video bot** `video` | `bili_companion`: browses Bilibili recommendations by interest, watches a priority live room, optional danmaku & comments; watches frames aligned with the original audio; writes SHA-256-verified autobiography & live presence snapshots into shared memory | Linux server (needs `ffmpeg` and a C++ compiler) |
| **Desktop pet** `pet` | Windows desktop pet: screen commentary, voice chat, confirmation-gated PC actions, live Bilibili status readout, and fixed-file shift handoff synced back into memory | Windows PC |

## Architecture

### System overview

![System overview: the QQ bot, video bot and desktop pet share one memory core; every model request leaves through the local gateway](docs/assets/overview.en.svg)

- **One memory core, three embodiments**: the QQ bot reads and writes the core memory store directly; the desktop pet files its conversations and screen experiences under the owner's private session; the video bot keeps its own watch database, and `hakimi-memory-bridge` exchanges verified, privacy-sanitized digests with the core every 30 minutes in both directions (its own Bilibili autobiography never loops back as an interest cue).
- **One exit for model calls**: every module's model requests go through the local gateway at `https://127.0.0.1:18765`, with one ledger and one spending cap; the upstream key lives only in the gateway folder and no module process can read it. When needed, `aux_config.json` / `antigravity_tasks.json` can point review, hot-backup, fallback and similar duties at independent HTTP APIs or CLI agents.
- **One codebase, config-only differentiation**: a minimal single-API install runs the exact same repository code as a multi-provider, multi-agent production deployment; extra responders and supervisors are enabled strictly by files in your **instance folder** (default `~/hakimi-data`, `HAKIMI_ROOT`; QQ runtime files live in `<root>/official_test_runtime/`).
- **One upstream API is enough**: the gateway supports Google Gemini, Gemini-compatible endpoints, or any OpenAI Chat Completions compatible API (DeepSeek, OpenRouter, local servers, etc.), and records every call in `gateway_ledger.sqlite3`.

### How one QQ message is handled

![How one QQ message is handled: receive, decide whether to reply, build the prompt, run the model turn, commit the reply, then curate memory asynchronously](docs/assets/qq-turn.en.svg)

- **Decide first**: @-mentions and DMs are handled right away; follow-ups the same person adds within a short window are merged (optionally sped up by the C++17 extension `bridge/followup.cpp`): merged before dispatch, held after it, and anything already answered is not answered again. Other messages build up context and are scored before the bot decides to join in.
- **A stable prompt prefix**: fixed content such as the persona and tool declarations comes first and the changing chat history last, so the upstream prompt cache can hit; memory is recalled only when the topic calls for it.
- **The model turn can use tools**: web search (with `[W1]` source snapshots), memory lookup, formula rendering, stickers, drawing and more; when the main model fails, the turn passes to the hot-backup and fallback routes (off by default).
- **One more check before sending**: if someone spoke in between, the reply quotes its target; one person can trigger at most 7 replies per rolling 30 minutes. After the reply window, `curation` updates event cards and impressions in the background and writes them back to memory.

### Video bot

![Video bot pipeline: pick content, slice and align, observe, act; finished watches become an autobiography that the memory bridge brings into shared memory](docs/assets/video.en.svg)

- Videos and live streams are processed in chunks: FFmpeg samples 2 frames per second, and a bundled C++ helper aligns each frame's real timestamp with the neighbouring original audio and a local speech transcript before the model sees them; static, silent chunks are skipped without a model call.
- Watching has its own daily/monthly budget; danmaku only goes to the priority live room you choose and is rate-limited, and comments are off by default.
- Finished watches become SHA-256-verified autobiography snapshots synced into `session='self:bilibili'`: they are recalled only when a chat topic genuinely matches, adding zero tokens to unrelated QQ chat. A lightweight live `presence.json` is added on QQ only for the owner or when someone asks what Hakimi is up to, and always on the desktop pet.
- Autobiography entries expire by watch depth (45–60 days high-interest, 14 days normal, 5 days low-interest, 240 active items by default) and are physically purged together with their FTS rows, embeddings and orphaned graph edges; `bili_companion` trims old evidence and acknowledged queue rows daily. Each live session of a room is remembered separately.

### Package layers

![Seven-layer package layout: hakimi goes from L0 foundation to L6 entry and ops; imports only point to lower layers](docs/assets/layers.en.svg)

The main package `hakimi` (`src/hakimi/`) has seven layers and a lower layer never imports a higher one. `hakimi arch --check` and `tests/test_architecture.py` enforce this statically, and there are currently **no upward imports at all**; the few cross-layer calls (such as the model session committing its reply through the turn coordinator) are listed one by one with their reasons in `architecture.py`, and that list only shrinks. The video companion lives alongside it in `bili_companion/`, and the Windows desktop pet in `desktop_pet/` (with the root compatibility entry `desktop_pet_agent.py`).

### Code map: which files a message passes through

![Code map: the source files one QQ message passes through in the worker (I/O) and agent (reply) processes, which hand over through the turn state](docs/assets/code-map.en.svg)

On the server the QQ bot is two processes: the **worker** receives messages, decides, queues and delivers replies; the **agent** claims turns, builds the prompt and runs the model and tools. They never call each other directly. They hand over through the turn coordinator (`bridge/turn_coordinator.py`) in `turn_state.json`: the worker publishes a turn, the agent claims it and commits a reply, and the worker delivers it.

Each source file does one job and is named after it; a single file is normally under 30 KB:

| To change | Open |
|---|---|
| Incoming messages, images, delivery receipts | `transport/official_lane.py` (worker main loop), `official_transport.py` (official QQ), `onebot_websocket.py` (OneBot) |
| Whether to reply, follow-up merging, cold-group topics | `bridge/daemon_ingress.py` (ingress), `daemon_directed.py` (@ and DMs), `conversation_scheduler.py` and `scheduler_*.py` (scoring, windows), `daemon_proactive.py` (cold groups) |
| Queueing, claiming, committing, per-user limits | `bridge/turn_publishing.py`, `turn_claims.py`, `turn_commit.py`, `turn_quotas.py`, the parts of `TurnCoordinator` |
| Prompt content | `prompt/prompt_context.py` (assembly), `turn_context.py` (per-turn context), `turn_guidance.py` (style and situation notes), `context_memory.py` (memory and style examples) |
| Which model replies, which tools it gets | `models/turn_decision.py` (decision model, passed into the prompt layer by `ops/cloud_service.py`), `models/reply_lanes.py`, `models/vertex_route.py` |
| The model turn and tool loop | `models/vertex_turn.py` (requests, retries, tool loop), `vertex_session.py` (running a single tool), `vertex_declarations.py` (tool declarations) |
| The tools themselves | `tools/qq_cli_calls.py` (dispatch), `bilibili_video.py` (Bilibili watching), `image_validation.py` (image checks) and more |
| Post-reply curation, impressions, affinity | `curation/impression_events.py`, `impression_scoring.py`, `review_backfill.py` |
| Video bot | `bili_companion/runtime/watcher.py` and `watcher_*.py` (main loop), `cognition/live.py` and `live_*.py` (observing, deciding), `runtime/qq_request.py` (watching for QQ) |

[docs/architecture.md](docs/architecture.md) (Chinese) has the full feature-to-source table, each layer's duties and the notes on the file splits.

### When something goes wrong

- **One command for a whole turn**: `hakimi trace --at "2026-12-06 18:48" --tz UTC` lines up I/O, scheduling, model requests, gateway receipts, every tool call and the video bot's requests on one timeline; `--trigger <ID>` narrows it to one turn. It prints metadata only (times, states, error codes), never chat text.
- **Every tool call is logged**: each tool call the model makes writes one line to `state/tool_calls.jsonl` (tool, outcome, error code, time, lane and model). Tools can attach log-only diagnostics the model never sees, e.g. which account, step and provider error code made a video summary fail.
- **Accounts behind each profile**: in `bili_companion/`, `PYTHONPATH=src python -m bili_companion.runtime.profiles --config <watcher.json>` lists each video-bot model profile with its account fingerprint, models and uses, and flags profiles whose name hides what they are used for.
- [docs/diagnostics.md](docs/diagnostics.md) (Chinese) maps every state file and says which folder is production.

## Single-API Default and Independent Auxiliaries

Every secondary model call and background supervisor is decoupled behind `<instance>/aux_config.json` and the collapsed **“高级与独立 API” (Advanced & independent APIs)** section in `/setup.html`:

| Capability | Key in `aux_config.json` | Open-source default | Optional independent modes |
|---|---|---|---|
| **Post-reply review & daily events** | `review` | `mode: "main_gateway"` (reuses main gateway) | `custom_api` (separate OpenAI/Gemini HTTP API), `companion_duty`, or `disabled` |
| **QQ primary hot-backup route** | `qq_backup` | `enabled: false` (`mode: "disabled"`) | `custom_api` (separate OpenAI/Gemini HTTP API with optional `fallback_model`) or `companion_duty` |
| **Timeout / outage fallback responder** | `fallback` | `enabled: false` (`backend: "http_api"`) | Enable with an independent HTTP API (no external CLI required) or external `dsh` CLI |
| **Context & continuation judge** | `context_judge` | `mode: "heuristic"` (local rules, zero API calls) | `main_gateway`, `custom_api`, or `dsh` |
| **Search pre-routing & paid search** | `search_routing` | `enabled: false`, `judge_mode: "local_rules"`, `paid_search_mode: "disabled"` | Enable pre-search judge (`main_gateway` / `custom_api` / `dsh`) and DeepSeek paid search; optionally enable `dsh_on_budget` to search with the DSH account when reservations are declined or a provider reports a quota limit (separate charges may apply). Off by default; public sources remain available |
| **Daily diary fallback** | `diary.fallback_enabled` | `false` (main model only) | `true` (falls back to the configured `fallback` backend if primary fails) |
| **Ops watchdog / Terra supervision / Sol repair / Help queue** | `ops.*` | All 4 toggles `false` (zero extra supervisor processes) | Toggle each independently (`watchdog_enabled`, `terra_supervision_enabled`, `sol_repair_enabled`, `codex_help_enabled`) with `main_gateway`, `custom_api`, or `codex_cli` |

> Leave all auxiliary settings at their defaults for zero-dependency single-API operation. Linux instances can also configure optional Antigravity CLI task routing in `<instance>/antigravity_tasks.json` for `complex` QQ questions, `reflection` passes, and `diary` drafts. Whenever you want a separate model or CLI agent for redundancy or supervision, configure it in `/setup.html` or `<instance>/aux_config.json` and verify with `hakimi config check`. See [docs/configuration.md](docs/configuration.md) (Chinese) for schema details.

## Features

**Conversation & scheduling**
- Replies immediately to @-mentions and private messages while briefly buffering and merging consecutive clarifications from the same sender (using optional C++17 native rules or pure Python), merging before dispatch, holding after it and dropping re-told answers so one person's burst gets one reply; unpacks nested forwarded QQ records for context review.
- Collects context and scores each turn before deciding to speak, yielding in busy groups; auto-quotes target messages when intervening replies arrive; opens topics on configurable cold-group windows.
- Per-user rate limit: one person can trigger at most 7 replies per rolling 30 minutes across routes, stopping spam and bounding cost.

**Memory, relationships & diary**
- Verbatim storage with SQLite FTS5 + optional exact local dense retrieval (`bge-small-zh-v1.5`), strictly isolated per group so private chats never leak into group replies.
- Per-person notebooks, affinity and closeness scores (sources tracked separately), familiarity, and memory graph; `hakimi.curation` updates event cards and impressions asynchronously after reply windows and quietly reviews members every two hours.
- Bilibili autobiography (`B站亲历`) recalled naturally on matching topics with tiered TTL expiry and physical pruning.
- Illustrated private diary written nightly at 22:30 (New York time), retried automatically the same night if it fails, with LaTeX layout, PDF export, and optional delivery to verified owner DMs.
- Optional Hakimi daily report: at 08:00 New York time it gathers public tech and AI news (politics filtered out) into a 2–3 page A4 report; only when someone in QQ asks are the read/send tools added to the end of the context, and the pages go out as sharp images with a guard against sending twice.

**Web retrieval & citations**
- Public web search and bounded HTTPS page reads (including news/encyclopedia recovery and anime calendar), strictly obeying per-user network bans without bypassing CAPTCHAs or paywalls.
- Immutable `[W1]` source snapshots (`web.sources`) scoped to delivered replies so follow-up quotes can inspect citations offline.
- Optional metered native Google Search Grounding, DeepSeek paid search, and `dsh_on_budget` fallback.

**Media & voice**
- Reads authorized images; shows GIFs to the model as a time-ordered storyboard; watches Bilibili and QQ mini-program videos via on-demand frame sampling (linkless mini-app cards are looked up by their exact title); shrinks large images before uploading them to QQ and retries dropped uploads.
- Renders Markdown/TeX formulas locally as images; picks context-appropriate stickers and collects member stickers.
- Optional ordered multi-model AI drawing (off by default) with single quota reservation and daily/monthly caps configured in drawing settings.
- Optional QQ voice (`hakimi.voice`, off by default): local CPU speech-to-text (kept session-private, never saved to long-term memory) and explicit-request TTS/short humming using user-authorized reference clips only; see [docs/voice.md](docs/voice.md).

**Console & operations** (loopback only at `127.0.0.1:18768`, token-protected, reached through an SSH tunnel)
- Relationship graph, profiles across groups, message log, activity view (showing reply channel and trigger alongside model tier), legacy group/member matching, video activity, review history, model budget, drawing settings, and `/setup.html`.
- Local model gateway ledger with monthly cap enforcement; optional watchdog, Terra style supervision, Sol minimal repair, and expert help queue (all off by default).

The full feature list and toggles live in [docs/features.md](docs/features.md) (Chinese).

## Quick start (Linux server)

Requires Python 3.12+ and git; the video module also needs `ffmpeg` and a C++ compiler (`sudo apt install ffmpeg g++` on Debian/Ubuntu) to build the frame-and-audio alignment helper. Tested on Ubuntu and Debian. During installation, `setup.py` automatically compiles the optional C++17 follow-up classifier (`hakimi.bridge._followup_rules`) when a compiler is available and falls back seamlessly to pure Python otherwise.

```bash
git clone https://github.com/yemaodiaoling-max/Hakimi_Robot_Wither.git hakimi && cd hakimi
deploy/install.sh --modules qq,video,pet      # QQ bot only: --modules qq
# add --vector for local semantic memory search (about 500 MB)
```

The installer creates a virtual environment, the instance folder (default `~/hakimi-data`), the gateway certificate and the console token, and starts the **gateway** and the **console** as systemd user services. It never asks for keys.

Then open the setup panel:

```bash
# on your own computer: open a tunnel (the console listens on the server's loopback only)
ssh -L 18768:127.0.0.1:18768 user@server
# on the server: print the address with the token
HAKIMI_ROOT=~/hakimi-data .venv/bin/hakimi setup url
```

Open the printed `http://127.0.0.1:18768/setup.html#token=...` in your browser and fill in:

1. **Modules**: tick the modules you want.
2. **Model and key**: enter a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) or switch to **OpenAI-compatible** for DeepSeek / OpenRouter / local endpoints. Click “检测” (check) to list models, then pick your main and light models.
3. **Owner and persona**: the bot's name, what it should call you, and your ID.
4. **QQ bot**: create a bot on the [QQ open platform](https://q.qq.com) and enter its AppID, AppSecret and test group number.
5. **Bilibili**: log in by QR code (or paste a cookie); optionally choose a priority live room.
6. **Desktop pet**: choose local or SSH and copy the generated `pet_connection.json`.
7. **Optional — Advanced & independent APIs**: skip this if you want single-API mode; expand **「高级与独立 API」** only when wiring dedicated endpoints or CLI agents for review, QQ hot-backup, fallback, judges, or ops supervision.

Tick “保存后重启相关服务” (restart affected services after saving) and save: the panel writes each module's configuration and starts its services. Check them with `systemctl --user status 'hakimi-*'`.

> To keep the bot running after you log out of SSH: `sudo loginctl enable-linger $USER`.
>
> The daily report is off by default; turn it on with `systemctl --user enable --now hakimi-daily-report.timer`.

## Desktop pet (Windows)

```powershell
git clone https://github.com/yemaodiaoling-max/Hakimi_Robot_Wither.git hakimi; cd hakimi
python -m venv .venv; .venv\Scripts\pip install -e .[pet]
# save the content generated in the setup panel's desktop pet section as desktop_pet\pet_connection.json
.venv\Scripts\python desktop_pet\pet_app.py
```

Choose “local” when the bot runs on the same Windows PC (the pet starts its back end locally), or “SSH” when it runs on a server (the pet talks to it over one persistent SSH connection). Every action on your computer (opening an app, running a command, keyboard or mouse input) first shows a confirmation button and only runs after you click “允许” (allow). Live Bilibili companion status can be queried via `desktop_pet\pet_cli.py bili-status`, and long-running watch shifts use fixed-file handoff (`rotate` / `handoff-sync`) to avoid context bloat.

## Persona and identity

Persona and prompts are text files, so no code changes are needed:

- **Persona**: edit it in the setup panel's persona section, or put a file with the same name in `<instance>/persona/` to override the packaged default in `src/hakimi/persona/`. What each file is for is listed in the [persona guide](src/hakimi/persona/README.md) (Chinese); the video module's persona is in `bili_companion/personas/`.
- **Owner and group vocabulary**: `<instance>/owner.json`, generated by the setup panel and open to manual additions (the comments below are for explanation only; the real file cannot contain comments):

  ```jsonc
  {
    "name": "主人",                 // what the bot calls you
    "short_name": "主人",           // shorter name for casual speech
    "aliases": ["your group card"], // other nicknames that identify you
    "ids": ["<official member id>"],// your accounts; they have admin rights
    "pet_session": "private:<id>",  // private session the desktop pet files its memories under
    "known_bot_ids": [],            // other bots in your groups, never treated as people
    "local": {
      "privacy_phrases": [],        // phrases that mark a desktop observation as a private chat (kept out of shared memory)
      "public_group_keywords": [],  // window titles containing these are public groups
      "signature_terms": [],        // running jokes and nicknames kept longer as core memories
      "no_instant_wake_ids": []     // spam accounts whose @-mentions do not wake the bot instantly
    }
  }
  ```

Restart the affected services afterwards (`systemctl --user restart 'hakimi-*'`).

## Commands

```bash
hakimi modules                 # installed / enabled modules (including aux_config.json ops gating)
hakimi arch                    # print the seven-layer package layout and module sizes
hakimi arch --check            # statically verify downward-only import direction
hakimi trace --at "YYYY-MM-DD HH:MM" --tz UTC   # one turn around that time as a timeline (metadata only)
hakimi setup status            # what is configured (keys are never shown)
hakimi gateway status          # gateway: upstream, model mapping, requests and estimated cost this month
hakimi gateway models          # models available to the upstream key
hakimi config check            # validate instance configuration files (including aux_config.json)
hakimi features                # feature list and on/off state
systemctl --user status 'hakimi-*'
journalctl --user -u hakimi-agent -f   # follow the reply service log
```

## Updating

```bash
cd hakimi && git pull
.venv/bin/pip install -e ".[qq,video]"        # match the modules you use; skip if dependencies did not change
systemctl --user restart 'hakimi-*.service'
```

Data and configuration in the instance folder are not touched by updates.

## Data and privacy

- **Keys stay on your server**: the main model key is stored in the gateway folder (mode 0600) and no module process can read it; the QQ AppSecret, fallback keys, and independent auxiliary API keys configured in `/setup.html` (stored under `provider` and `aux` in `credentials.fernet`) are Fernet-encrypted in `~/.config/hakimi/`; the Bilibili cookie is encrypted in the video module's private folder. The panel only shows “saved / not set” and never echoes a value.
- **Chats, memory and diaries live in the instance folder**, not in the code repository; `.gitignore` excludes these folders. Do not commit your instance folder to git.
- **Privacy boundaries**: memory is scoped per group and group replies never quote private chats; when the desktop pet sees you chatting privately with someone it keeps you company without writing to shared memory or shift handoffs; modules exchange only privacy-sanitized summaries and never duplicate private messages or account IDs.
- **Console security**: listens on `127.0.0.1` only, requires the token, and checks same-origin on every write.

## Development and tests

```bash
python -m hakimi arch --check                    # enforce seven-layer import direction
python tests/run_tests.py                        # main suite (cases in tests/known_stale.py run as expected failures)
cd bili_companion && PYTHONPATH=src python -m unittest discover -s tests
```

- The code layout and layer boundaries are described in [docs/architecture.md](docs/architecture.md) (Chinese). Register new features in `src/hakimi/features/registry.py`, then refresh the feature list with `hakimi features --markdown`.
- Tests use only scrubbed data and fake identities (`tests/fixtures/`); they never send real messages or model requests.
- The main suite currently has a few known stale cases; please make sure a change adds no new test or architecture failures.
- Issues and pull requests are welcome.

## Documentation

The documents are written in Chinese.

- [Modules](docs/modules.md): what each module installs, which services it starts and how they share memory
- [Architecture](docs/architecture.md): seven-layer layout, import rules, feature-to-source table, file splits and code-vs-data separation; the README diagrams are generated by `docs/assets/diagrams.py`
- [Diagnostics](docs/diagnostics.md): what each state file records and how to use `hakimi trace`
- [Model gateway](docs/gateway.md): model mapping, unit prices and monthly cap, proxy, compatible endpoints
- [Configuration](docs/configuration.md) · [Features](docs/features.md) · [Web search routing](docs/search-routing.md)
- [Memory & Bilibili bridge](docs/memory_operation.md) · [Diary](docs/diary_operation.md) · [Math rendering](docs/math_tool.md) · [Bilibili video observation](docs/bilibili_video_operation.md) · [Fallback model](docs/fallback_operation.md) · [Voice](docs/voice.md)
- [Persona and prompts](src/hakimi/persona/README.md): rename the bot, change its personality, add style samples
- Video module: [bili_companion/README.md](bili_companion/README.md)

## License

[MIT](LICENSE).

This project is not affiliated with Tencent, Bilibili or Google. Follow each platform's rules when using a QQ bot or a Bilibili account; automatic danmaku and comments are off by default, so check that they comply before turning them on.
