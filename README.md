# snowluma-qq-bridge

把一个 QQ 小号接成你自己的 AI 助手入口：你在大号上发消息，小号背后的 agent 读到后回复，回复再经小号发回来。支持**连发合并**（连发几条只回一次）、**中途打断**（回答途中补充新消息，旧回复作废合并重答）、**主人指令**（锁屏、发空间动态等）和 **QQ 空间**相关扩展动作。

Turn a secondary QQ account into your own AI assistant entry point: you send messages from your main account, the agent behind the secondary account reads and replies, and the reply comes back through that account. It supports **message batching** (several rapid messages get one reply), **mid-reply interruption** (new messages during answering invalidate the pending reply and trigger a merged re-answer), **owner commands** (lock screen, post to Qzone, etc.), and **Qzone** extension actions.

> ⚠️ 风险提示：本项目依赖非官方协议端（SnowLuma）接入桌面 QQ，属于非官方自动化，**账号有被限制甚至封号的风险**。请只用小号、自行评估后果。本项目与腾讯、SnowLuma 官方均无关联，仅供学习交流。
>
> ⚠️ Risk notice: This project relies on an unofficial protocol client (SnowLuma) attached to desktop QQ. It is unofficial automation, and **your account may be restricted or even banned**. Use only a secondary account and assess the risk yourself. This project is not affiliated with Tencent or the SnowLuma project, and is for learning purposes only.

## 原理 / How it works

```
┌─────────┐   私聊    ┌──────────────┐  接入进程   ┌────────────────┐
│ 你的大号 │ ───────▶ │ 桌面 QQ(小号) │ ◀───────── │ SnowLuma 协议端 │
└─────────┘          └──────────────┘            └───────┬────────┘
      ▲                                                  │ OneBot
      │ 回复                                              │ WebSocket
      │                                          ┌───────▼────────┐
      └──────────────────────────────────────────│  qq_bridge.py  │
                                                 └──┬──────────▲──┘
                                       写队列/通知 │          │ 写回复
                                            ┌──────▼──────────┴──┐
                                            │ 你的 agent / LLM   │
                                            │ (任意能读写文件的)  │
                                            └────────────────────┘
```

1. **SnowLuma** 是 QQ 协议端：它不自己登录，而是接入一台已经扫码登录好的桌面 QQ 进程，把收发消息能力以 **OneBot** 协议（QQ 机器人生态的通用接口标准）暴露出来——WebSocket 服务端推事件（收到消息等）、HTTP/WebSocket 动作发消息（`send_private_msg` 等）。
2. **qq_bridge.py**（本项目）连 SnowLuma 的 OneBot WebSocket，只处理你大号（`OWNER_QQ`）的私聊，做攒批/打断/指令分流，并通过三个本地文件和你的 agent 解耦：
   - `qq-queue.txt`：结构化队列（JSONL），每行一条记录（`batch` / `interrupt` / 普通消息）；
   - `qq-alert.txt`：给 agent 的唤醒通知（带 BATCH/INTERRUPT 说明，适合被文件监听或定时巡逻读取）；
   - `qq-cmd.txt`：agent 把回复**追加**写到这里，桥接监听到新增内容就发回 QQ；以 `QZONE:` 开头的行会发成空间动态。
3. **你的 agent** 随便用什么实现：一个监听文件的脚本、一个 LLM 运行时、甚至你手动往 `qq-cmd.txt` 里打字，都能跑通。桥接本身不绑定任何模型或平台。

为什么用文件解耦：简单、可调试（打开文件就能看卡在哪一步）、agent 挂了重启不丢队列、不用给桥接开额外端口。

1. **SnowLuma** is the QQ protocol client: it does not log in by itself, but attaches to an already logged-in desktop QQ process and exposes messaging through the **OneBot** protocol (the common interface standard in the QQ bot ecosystem) — a WebSocket server pushes events (incoming messages, etc.), and HTTP/WebSocket actions send messages (`send_private_msg`, etc.).
2. **qq_bridge.py** (this project) connects to SnowLuma's OneBot WebSocket, handles only private chats from your main account (`OWNER_QQ`), routes batching / interruption / commands, and decouples from your agent through three local files:
   - `qq-queue.txt`: a structured queue (JSONL), one record per line (`batch` / `interrupt` / plain message);
   - `qq-alert.txt`: wake-up notifications for the agent (with BATCH/INTERRUPT notes, suited to file watchers or periodic polling);
   - `qq-cmd.txt`: the agent **appends** replies here; the bridge watches for new content and sends it back to QQ. Lines starting with `QZONE:` become Qzone posts.
3. **Your agent** can be anything: a file-watching script, an LLM runtime, or even you typing into `qq-cmd.txt` by hand. The bridge is not tied to any model or platform.

Why decouple through files: it is simple and debuggable (open a file to see where things are stuck), the queue survives agent restarts, and the bridge needs no extra ports.

## 连发合并与中途打断 / Message batching and interruption

真人聊天是连发的：一条问题拆成三四条短消息发。如果每条都触发一次回答，就会回三四遍、还答非所问。本桥接的处理：

- **攒批（debounce）**：主人消息先攒着，最后一条后 `DEBOUNCE_SECONDS`（默认 2 秒）没新消息，就把这一批合并成一个 `BATCH` 记录交给 agent，一次回答；但一批最长攒 `MAX_WAIT_SECONDS`（默认 6 秒），防止一直发一直等。
- **中途打断（interrupt）**：BATCH 已交给 agent、回复还没发出来时又来新消息，立刻写一条 `INTERRUPT` 记录（旧消息 + 新消息合并），并声明**旧待发回复作废**；agent 应按合并后的内容重新回答。
- **回复 hold**：agent 写进 `qq-cmd.txt` 的回复先 hold `REPLY_HOLD_SECONDS`（默认 1.5 秒）再发，给中途新消息留打断窗口；如果 hold 期间来了新消息，就等 agent 更新回复，超过 `INTERRUPT_WAIT_SECONDS`（默认 8 秒）还没更新则丢弃旧回复，避免把过时答案发出去。已发出的消息不撤回。
- **多行合并**：`qq-cmd.txt` 里一次写入的多行普通文本合并成一条 QQ 消息发送；主人连发的指令回复也合并成一条。
- **只回一次**：回复发出后清空攒批与 awaiting 状态，防止同一批被重复提交、重复回答。

agent 侧约定：读到 `BATCH` 就合并回答一次；读到 `INTERRUPT` 就放弃正在写的旧回复，按合并内容重答；回复追加写 `qq-cmd.txt`（不要覆盖历史，桥接靠增量 diff 判断新内容）。

People chat in bursts: one question split across three or four short messages. If each triggered its own answer, you would get three or four replies, often off-topic. This bridge handles it as follows:

- **Debounce**: owner messages are collected first. After `DEBOUNCE_SECONDS` (default 2s) with no new message, the batch is handed to the agent as one `BATCH` record for a single answer; a batch waits at most `MAX_WAIT_SECONDS` (default 6s) so continuous typing cannot stall it forever.
- **Interrupt**: if a new message arrives after a BATCH was handed over but before the reply is sent, an `INTERRUPT` record is written immediately (old + new messages merged) declaring the **pending reply invalid**; the agent should re-answer from the merged content.
- **Reply hold**: replies written to `qq-cmd.txt` are held for `REPLY_HOLD_SECONDS` (default 1.5s) before sending, leaving a window for interruption. If a new message arrives during the hold, the bridge waits for an updated reply and discards the old one after `INTERRUPT_WAIT_SECONDS` (default 8s), so stale answers are never sent. Sent messages are not recalled.
- **Multi-line merge**: multiple plain-text lines written to `qq-cmd.txt` at once are merged into one QQ message; rapid command confirmations are merged too.
- **Reply once**: after sending, batching and awaiting state are cleared so the same batch is never submitted or answered twice.

Agent-side contract: on `BATCH`, answer once from the merged content; on `INTERRUPT`, abandon the reply in progress and re-answer from the merged content; append replies to `qq-cmd.txt` (never overwrite history — the bridge detects new content by incremental diff).

## 指令 / Owner commands

主人（`OWNER_QQ`）发的消息如果命中指令关键词，桥接直接执行并回一句确认，不进 agent 队列。**默认关闭**，设置 `ENABLE_OWNER_COMMANDS=1` 才启用；只对主人号生效，其他人发同样的词只会被记录、不会执行。

内置的是示例钩子，按你自己的设备改 `exec_owner_command`：

| 指令（包含关键词即可） | 示例行为 |
| --- | --- |
| `锁屏` | 往 `PHONE_CMD_FILE` 写一行 `key 26`（给手机桥接的锁屏键码示例） |
| `停止刷` / `停刷` / `别刷` | 写 `STOP_FLAG_FILE` 停止标记，并通知设备桥接回桌面 |
| `继续刷` / `接着刷` | 删除停止标记，通知设备桥接继续 |
| `动态:内容` / `发动态 内容` / `发空间 内容` | 通过 OneBot 扩展动作发一条 QQ 空间动态 |

`PHONE_CMD_FILE` / `STOP_FLAG_FILE` 是给「另一台设备桥接」留的通用文件接口（比如一台备用机监听命令文件执行点击/按键）；不配置就只是回一句提示，不会报错。想加自己的指令（开空调、查状态、跑脚本……），在 `exec_owner_command` 里加分支即可——注意：**指令等于远程控制权限**，只对主人号开放、别把危险操作做成关键词。

If an owner (`OWNER_QQ`) message matches a command keyword, the bridge executes it directly and replies with a confirmation, without entering the agent queue. Commands are **off by default**; set `ENABLE_OWNER_COMMANDS=1` to enable them. They only work for the owner account — the same words from anyone else are merely recorded, never executed.

The built-ins are example hooks; adapt `exec_owner_command` to your own devices:

| Command (keyword match) | Example behavior |
| --- | --- |
| `锁屏` (lock screen) | Write a `key 26` line to `PHONE_CMD_FILE` (example lock keycode for a phone bridge) |
| `停止刷` / `停刷` / `别刷` (stop) | Write the `STOP_FLAG_FILE` stop flag and tell the device bridge to return home |
| `继续刷` / `接着刷` (resume) | Remove the stop flag and tell the device bridge to continue |
| `动态:内容` / `发动态 内容` / `发空间 内容` | Post to Qzone via a OneBot extension action |

`PHONE_CMD_FILE` / `STOP_FLAG_FILE` are generic file interfaces for "another device bridge" (e.g. a spare phone watching a command file to perform taps/keys); leaving them unset just yields a hint reply, no error. To add your own commands (air conditioner, status checks, scripts...), add branches in `exec_owner_command` — note that **commands are remote-control privileges**: keep them owner-only and never make dangerous actions a keyword.

## QQ 空间与 QAPI 点赞 / Qzone and QAPI likes

发空间动态走 OneBot 扩展动作 `send_qzone_msg`（动作名可用 `QZONE_SEND_ACTION` 改），两种触发方式：主人发 `动态:内容`，或 agent 在 `qq-cmd.txt` 写一行 `QZONE:内容`。

空间**点赞**这类能力属于各协议端的 QAPI/扩展动作，**不同协议端、不同版本的动作名和参数并不统一**，OneBot 标准里也没有。所以本项目不写死一个猜的接口，而是提供 `like_qzone(ws, params)` 桩函数：

1. 先查你所用 SnowLuma 版本的 OneBot 扩展/QAPI 文档，确认空间点赞的动作名与所需参数（如动态 id、作者 uin 等，以文档为准）；
2. 把动作名填到环境变量 `QZONE_LIKE_ACTION`；
3. 按文档组装 `params` 后调用 `like_qzone`。未配置时它会直接报错，避免把猜的请求发出去。

同理，评论、转发、删动态等空间操作都可以按这个模式加：先核对协议端文档，再填动作名。

Posting to Qzone uses the OneBot extension action `send_qzone_msg` (rename via `QZONE_SEND_ACTION`), triggered either by the owner sending `动态:内容` or the agent writing a `QZONE:内容` line to `qq-cmd.txt`.

Qzone **likes** and similar features belong to each protocol client's QAPI/extension actions; **action names and parameters differ across clients and versions**, and they are not part of the OneBot standard. So instead of hard-coding a guessed interface, this project provides a `like_qzone(ws, params)` stub:

1. Check the OneBot extension/QAPI docs for your SnowLuma version to confirm the like action name and required parameters (e.g. post id, author uin — follow the docs);
2. Put the action name in the `QZONE_LIKE_ACTION` environment variable;
3. Build `params` per the docs and call `like_qzone`. When unconfigured it errors out immediately, so no guessed request is ever sent.

Comments, reposts, deletions and other Qzone operations follow the same pattern: verify against the protocol client's docs first, then fill in the action name.

## 快速开始 / Quick start

前置：一台能长期开机的 Windows/Linux 电脑、桌面 QQ、Python 3.10+。

1. **登录小号**：在电脑上打开桌面 QQ，用小号扫码登录并保持在线（SnowLuma 是接入已登录进程，自己不登录）。
2. **装 SnowLuma**：到 [SnowLuma 的 GitHub Releases](https://github.com/TomyJan/SnowLuma/releases) 下载与你系统对应的完整版，解压后以与 QQ 相同的权限运行其启动器（Windows 上通常要管理员运行），浏览器打开它日志里给的本地 WebUI 地址，按引导设置密码并接入 QQ 进程。
3. **开 OneBot**：在 SnowLuma WebUI 里开启 OneBot：WebSocket 服务端（默认端口 3001），如需鉴权就设置 access token，并记下来填到下一步。
4. **配置桥接**：复制 `.env.example` 为 `.env` 并填写（或直接设环境变量）：
   - `OWNER_QQ`：你的大号 QQ 号（必填，只回复这个号）；
   - `ONEBOT_WS_URL`：默认 `ws://127.0.0.1:3001`；
   - `ONEBOT_ACCESS_TOKEN`：上一步设的 token，没设就留空；
   - 其余攒批时长、指令开关等见 `.env.example` 注释。
5. **运行**：

   ```bash
   pip install -r requirements.txt
   # 把 .env 里的变量加载进环境后：
   python qq_bridge.py
   ```

   Windows 可参考 `start-bridge.bat.example`（改名 `.bat` 后双击）；Linux/macOS 参考 `start-bridge.sh.example`。
6. **接 agent**：让你的 agent 监听 `qq-alert.txt` / `qq-queue.txt`，回复追加写 `qq-cmd.txt`。先手动验证：用大号给小号发一条消息，看 `qq-queue.txt` 有没有 BATCH 记录；往 `qq-cmd.txt` 追加一行文字，看大号有没有收到。
7. **日常使用**：每次开机顺序是「登录 QQ 小号 → 启动 SnowLuma 接入 → 启动桥接」。电脑关机/睡眠期间小号离线，消息要等上线后才处理。

Prerequisites: an always-on Windows/Linux computer, desktop QQ, and Python 3.10+.

1. **Log in the secondary account**: open desktop QQ, scan to log in with the secondary account, and keep it online (SnowLuma attaches to the logged-in process; it does not log in itself).
2. **Install SnowLuma**: download the full build for your OS from [SnowLuma's GitHub Releases](https://github.com/TomyJan/SnowLuma/releases), unzip it, and run its launcher with the same privileges as QQ (usually as administrator on Windows). Open the local WebUI address from its log in a browser, set a password, and attach to the QQ process as guided.
3. **Enable OneBot**: in the SnowLuma WebUI, enable OneBot with a WebSocket server (default port 3001). Set an access token if you want authentication, and keep it for the next step.
4. **Configure the bridge**: copy `.env.example` to `.env` and fill it in (or set environment variables directly):
   - `OWNER_QQ`: your main QQ number (required; only this account gets replies);
   - `ONEBOT_WS_URL`: default `ws://127.0.0.1:3001`;
   - `ONEBOT_ACCESS_TOKEN`: the token from the previous step, or empty if none;
   - see `.env.example` comments for batching timings, command switches, etc.
5. **Run**:

   ```bash
   pip install -r requirements.txt
   # after loading the .env variables into your environment:
   python qq_bridge.py
   ```

   On Windows see `start-bridge.bat.example` (rename to `.bat` and double-click); on Linux/macOS see `start-bridge.sh.example`.
6. **Connect your agent**: have it watch `qq-alert.txt` / `qq-queue.txt` and append replies to `qq-cmd.txt`. Verify manually first: message the secondary account from your main account and check `qq-queue.txt` for a BATCH record; append a line to `qq-cmd.txt` and check your main account receives it.
7. **Daily use**: each boot, follow "log in secondary QQ → start SnowLuma and attach → start the bridge". While the computer is off or asleep the secondary account is offline, and messages wait until it is back.

## 配置一览 / Configuration

见 [`.env.example`](.env.example)，每项都有注释。注意：`.env` 里有你的 QQ 号和 token，**不要提交到 Git**（`.gitignore` 已默认忽略）。

See [`.env.example`](.env.example); every item is commented. Note: `.env` contains your QQ number and token — **never commit it to Git** (`.gitignore` already ignores it).

## 安全与脱敏 / Security and privacy

- 代码里不写死任何 QQ 号、token、密码、个人路径，全部走环境变量；
- 桥接只连本机 OneBot（默认 `127.0.0.1`），不要把 OneBot 端口暴露到公网；如需远程，先加 token 并走加密隧道；
- 只回复 `OWNER_QQ`，非主人消息只记录不回复；指令默认关闭、且只认主人号；
- 队列/通知文件里有聊天内容，注意保管，别随手分享或提交仓库（`.gitignore` 已忽略）。

- No QQ numbers, tokens, passwords, or personal paths are hard-coded; everything comes from environment variables;
- The bridge only connects to local OneBot (default `127.0.0.1`). Do not expose the OneBot port to the public internet; for remote access, add a token and use an encrypted tunnel;
- Only `OWNER_QQ` gets replies; non-owner messages are recorded but never answered. Commands are off by default and owner-only;
- Queue/notification files contain chat content — keep them safe, do not share or commit them (`.gitignore` already ignores them).

## 目录结构 / Project layout

```
qq_bridge.py              桥接主脚本（攒批/打断/指令/空间）
.env.example              配置模板（复制为 .env 填写）
requirements.txt          依赖（websockets）
start-bridge.bat.example  Windows 启动示例
start-bridge.sh.example   Linux/macOS 启动示例
```

```
qq_bridge.py              Main bridge script (batching / interruption / commands / Qzone)
.env.example              Configuration template (copy to .env and fill in)
requirements.txt          Dependencies (websockets)
start-bridge.bat.example  Windows launcher example
start-bridge.sh.example   Linux/macOS launcher example
```

## 常见问题 / FAQ

- **连不上 OneBot WS**：确认 SnowLuma 已接入 QQ 进程、OneBot WebSocket 服务端已开启且端口一致、token 一致；桥接断线会自动每 3 秒重连，看控制台日志。
- **发了消息没进队列**：确认发消息的是 `OWNER_QQ` 那个号、桌面 QQ 小号在线；非主人消息只记录不触发 BATCH 回答。
- **回复发不出去**：确认回复是**追加**写进 `qq-cmd.txt`（覆盖写可能被增量 diff 吞掉）；回复会先 hold 1.5 秒，中途你又发了新消息则旧回复会被等更新/丢弃，这是打断机制在工作。
- **空间动态发不出去**：确认所用协议端版本支持 `send_qzone_msg` 扩展动作，动作名不同就改 `QZONE_SEND_ACTION`。

- **Cannot connect to OneBot WS**: confirm SnowLuma is attached to the QQ process, the OneBot WebSocket server is enabled with matching port and token. The bridge reconnects every 3 seconds; check the console log.
- **Messages never enter the queue**: confirm you sent from the `OWNER_QQ` account and the desktop secondary QQ is online. Non-owner messages are recorded but never trigger a BATCH answer.
- **Replies are not sent**: confirm replies are **appended** to `qq-cmd.txt` (overwriting can be swallowed by the incremental diff). Replies are held for 1.5s; if you send a new message meanwhile, the old reply waits for an update or is discarded — that is the interruption mechanism working.
- **Qzone posts fail**: confirm your protocol client version supports the `send_qzone_msg` extension action; if the name differs, change `QZONE_SEND_ACTION`.

## 许可证 / License

本桥接的**自有代码**以 MIT 许可发布（见 `LICENSE`）。

The bridge's **own code** is released under the MIT License (see `LICENSE`).

## 致谢与上游许可说明 / Acknowledgements and upstream license

- 本项目是独立编写的桥接脚本，**不包含 SnowLuma 的源代码**，只是通过 OneBot v11 WebSocket 与本地运行的 [SnowLuma](https://github.com/TomyJan/SnowLuma) 互操作；感谢 SnowLuma 项目提供的协议端。
- 注意：SnowLuma 本身**不是 MIT 许可**。其上游仓库现行 `LICENSE` 为「SnowLuma 源码可见非商业许可（Source-Available Non-Commercial License）」，限制商业使用与修改版公开发布；使用 SnowLuma 前请以其上游仓库的 `LICENSE` / `EULA.md` 为准。本仓库的 MIT 许可仅覆盖本桥接自有代码，不改变 SnowLuma 的许可条款。
- 本项目与腾讯、SnowLuma 官方均无关联。

- This project is an independently written bridge script and **contains no SnowLuma source code**; it merely interoperates with a locally running [SnowLuma](https://github.com/TomyJan/SnowLuma) over the OneBot v11 WebSocket. Thanks to the SnowLuma project for the protocol client.
- Note: SnowLuma itself is **not MIT-licensed**. Its upstream `LICENSE` is currently the "SnowLuma Source-Available Non-Commercial License", which restricts commercial use and public distribution of modified versions. Before using SnowLuma, follow its upstream `LICENSE` / `EULA.md`. This repository's MIT License covers only the bridge's own code and does not change SnowLuma's terms.
- This project is not affiliated with Tencent or the SnowLuma project.
