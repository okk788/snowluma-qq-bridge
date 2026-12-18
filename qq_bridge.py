#!/usr/bin/env python3
"""
qq-bridge: SnowLuma (OneBot) <-> local agent file bridge.

把一个 QQ 小号变成你自己的 AI 助手入口：
  - SnowLuma 接入已登录的桌面 QQ 进程，对外提供 OneBot WebSocket；
  - 本脚本连 OneBot WS，只处理 OWNER_QQ 发来的私聊；
  - 连发多条先攒批合并成一个 BATCH，一次回答，不一条一条回；
  - 回答中途来新消息会触发 INTERRUPT：旧待发回复作废，新旧合并重答；
  - 你的 agent（任意能读写文件的程序/LLM 运行时）读 qq-queue.txt /
    qq-alert.txt，把回复写进 qq-cmd.txt，本脚本负责发回 QQ。

所有账号、token、路径都走环境变量，代码里不写死任何个人信息。
配置见 .env.example，原理见 README.md。
"""
import asyncio
import json
import os
import time

import websockets


def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# ---- 配置（全部来自环境变量） -------------------------------------------
BASE_DIR = _env("QQ_BRIDGE_DIR", os.path.dirname(os.path.abspath(__file__)))
ALERT_FILE = os.path.join(BASE_DIR, "qq-alert.txt")   # 给 agent 的唤醒/通知
QUEUE_FILE = os.path.join(BASE_DIR, "qq-queue.txt")   # 结构化消息队列(JSONL)
CMD_FILE = os.path.join(BASE_DIR, "qq-cmd.txt")       # agent 把回复写到这里

OWNER_QQ = int(_env("OWNER_QQ", "0") or 0)            # 只回复这个 QQ 号
WS_URL = _env("ONEBOT_WS_URL", "ws://127.0.0.1:3001")
ACCESS_TOKEN = _env("ONEBOT_ACCESS_TOKEN")            # OneBot 鉴权 token，可空

DEBOUNCE = _env_float("DEBOUNCE_SECONDS", 2.0)        # 连发攒批窗口
MAX_WAIT = _env_float("MAX_WAIT_SECONDS", 6.0)        # 一批最长攒多久
REPLY_HOLD = _env_float("REPLY_HOLD_SECONDS", 1.5)    # 待发回复先 hold
INTERRUPT_WAIT = _env_float("INTERRUPT_WAIT_SECONDS", 8.0)  # 被打断后等新回复

# 可选：主人指令（默认关，见 README「指令」一节；开启前先想清楚权限边界）
ENABLE_OWNER_COMMANDS = _env("ENABLE_OWNER_COMMANDS", "0") == "1"
# 可选：把指令转发给另一台设备的命令文件（如手机桥接监听的文件），可空
PHONE_CMD_FILE = _env("PHONE_CMD_FILE")
STOP_FLAG_FILE = _env("STOP_FLAG_FILE")
# 可选：QQ 空间相关 OneBot 扩展动作名（不同协议端实现不同，见 README）
QZONE_SEND_ACTION = _env("QZONE_SEND_ACTION", "send_qzone_msg")
QZONE_LIKE_ACTION = _env("QZONE_LIKE_ACTION")  # 如你的协议端支持点赞再填


def append_queue(record):
    with open(QUEUE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_alert(user_id, text):
    with open(ALERT_FILE, "a", encoding="utf-8") as f:
        f.write(f"{time.time()}\n{user_id}\n{text}\n---\n")


def phone_cmd(text):
    """把一行指令写给外部设备桥接（未配置 PHONE_CMD_FILE 时什么都不做）。"""
    if not PHONE_CMD_FILE:
        return False
    with open(PHONE_CMD_FILE, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    return True


async def send_private(ws, user_id, message):
    await ws.send(json.dumps({
        "action": "send_private_msg",
        "params": {"user_id": user_id, "message": message},
    }))


async def send_qzone(ws, content):
    """发一条 QQ 空间动态（OneBot 扩展动作，协议端需支持）。"""
    await ws.send(json.dumps({
        "action": QZONE_SEND_ACTION,
        "params": {"content": content},
    }))


async def like_qzone(ws, params):
    """
    给 QQ 空间动态点赞（QAPI / OneBot 扩展动作）。

    不同协议端暴露的动作名和参数并不统一，所以这里不写死：
    先查你所用 SnowLuma 版本的 OneBot 扩展文档，把动作名填到
    QZONE_LIKE_ACTION、参数按文档组装后再调用。未配置时直接报错，
    避免把猜的接口发出去。
    """
    if not QZONE_LIKE_ACTION:
        raise RuntimeError(
            "QZONE_LIKE_ACTION 未配置：请先核对所用协议端的空间点赞动作名"
        )
    await ws.send(json.dumps({"action": QZONE_LIKE_ACTION, "params": params}))


async def exec_owner_command(ws, msg):
    """
    主人指令示例：命中返回回复文本（由攒批合并发送），非指令返回 None。
    这些只是示例钩子，按你自己的设备/需求改；默认关闭
    （ENABLE_OWNER_COMMANDS=1 才启用），且只对 OWNER_QQ 生效。
    """
    m = msg.strip()
    if "锁屏" in m:
        return "已锁屏" if phone_cmd("key 26") else "未配置设备桥接"
    if "停止刷" in m or "停刷" in m or "别刷" in m:
        if STOP_FLAG_FILE:
            with open(STOP_FLAG_FILE, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        phone_cmd("key 3")
        return "已停止"
    if "继续刷" in m or "接着刷" in m:
        if STOP_FLAG_FILE and os.path.exists(STOP_FLAG_FILE):
            os.remove(STOP_FLAG_FILE)
        phone_cmd("brush")
        return "继续"
    if m.startswith(("动态:", "动态：", "发动态", "发空间")):
        content = m.split(":", 1)[-1].split("：", 1)[-1]
        content = content.replace("发动态", "").replace("发空间", "").strip()
        if content:
            await send_qzone(ws, content)
            return "动态已发"
    return None


async def main():
    if not OWNER_QQ:
        raise SystemExit("请先设置环境变量 OWNER_QQ（只回复这个 QQ 号）")
    os.makedirs(BASE_DIR, exist_ok=True)
    processed = ""
    if os.path.exists(CMD_FILE):
        with open(CMD_FILE, encoding="utf-8") as f:
            processed = f.read()

    url = WS_URL
    headers = {}
    if ACCESS_TOKEN:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}access_token={ACCESS_TOKEN}"
        headers["Authorization"] = f"Bearer {ACCESS_TOKEN}"

    while True:
        try:
            async with websockets.connect(url, additional_headers=headers) as ws:
                print("connected to OneBot WS", flush=True)
                await send_private(ws, OWNER_QQ, "连接成功")

                # 攒批状态
                st = {
                    "pending": [],       # 攒批中的主人聊天消息
                    "superseded": [],    # 被打断的旧 BATCH，待与新消息合并
                    "cmd_replies": [],   # 攒批中的指令回复
                    "first_at": 0.0, "last_at": 0.0,
                    "batch_seq": 0,
                    "awaiting": None,    # 已提交、等 agent 回复的 BATCH
                    "last_owner_at": 0.0,
                }

                def flush_batch():
                    if not st["pending"] and not st["superseded"]:
                        return
                    st["batch_seq"] += 1
                    msgs = st["superseded"] + st["pending"]
                    bid = st["batch_seq"]
                    append_queue({
                        "ts": time.time(), "type": "batch", "batch_id": bid,
                        "user_id": OWNER_QQ, "msgs": msgs,
                        "msg": "\n".join(msgs),
                    })
                    append_alert(
                        OWNER_QQ,
                        f"[BATCH {bid} 共{len(msgs)}条，合并成一次回答，"
                        f"不要一条一条回]\n" + "\n".join(msgs),
                    )
                    st["awaiting"] = {"id": bid, "msgs": msgs}
                    st["pending"], st["superseded"] = [], []
                    print(f"batch {bid} flushed: {len(msgs)} msgs", flush=True)

                async def collector():
                    """攒批窗口到点：提交 BATCH；指令回复合并成一条发。"""
                    while True:
                        await asyncio.sleep(0.2)
                        now = time.time()
                        if (st["pending"] or st["cmd_replies"]) and (
                            now - st["last_at"] >= DEBOUNCE
                            or now - st["first_at"] >= MAX_WAIT
                        ):
                            flush_batch()
                            if st["cmd_replies"]:
                                text = "，".join(st["cmd_replies"])
                                st["cmd_replies"] = []
                                await send_private(ws, OWNER_QQ, text)
                                print("cmd reply sent:", text, flush=True)

                async def on_owner_msg(msg):
                    now = time.time()
                    if ENABLE_OWNER_COMMANDS:
                        reply = await exec_owner_command(ws, msg)
                    else:
                        reply = None
                    if not st["pending"] and not st["cmd_replies"]:
                        st["first_at"] = now
                    st["last_at"] = now
                    if reply is not None:
                        st["cmd_replies"].append(reply)
                        return
                    # 只有聊天消息打断待发回复，指令不打断
                    st["last_owner_at"] = now
                    if st["awaiting"] is not None:
                        old = st["awaiting"]
                        st["superseded"] = old["msgs"] + st["superseded"]
                        st["awaiting"] = None
                        merged = st["superseded"] + st["pending"] + [msg]
                        append_queue({
                            "ts": now, "type": "interrupt",
                            "batch_id": old["id"], "user_id": OWNER_QQ,
                            "msgs": merged, "msg": "\n".join(merged),
                        })
                        append_alert(
                            OWNER_QQ,
                            f"[INTERRUPT BATCH {old['id']} 旧待发回复作废，"
                            f"以下新旧{len(merged)}条合并成一次回答]\n"
                            + "\n".join(merged),
                        )
                        print(f"interrupt batch {old['id']}, "
                              f"merging {len(merged)} msgs", flush=True)
                    st["pending"].append(msg)

                async def watch_cmd():
                    """监听 qq-cmd.txt：agent 写进来的回复发回 QQ。"""
                    nonlocal processed
                    pending_reply = None
                    reply_at = 0.0
                    while True:
                        try:
                            if os.path.exists(CMD_FILE):
                                with open(CMD_FILE, encoding="utf-8") as f:
                                    content = f.read()
                                if content != processed:
                                    if processed and content.startswith(processed):
                                        new = content[len(processed):]
                                    else:
                                        new = content
                                    processed = content
                                    lines = [l.strip() for l in new.splitlines()
                                             if l.strip()]
                                    priv = []
                                    for line in lines:
                                        if line.startswith("QZONE:"):
                                            await send_qzone(ws, line[6:])
                                        else:
                                            priv.append(line)
                                    if priv:
                                        # 多行合并成一条；新回复替换 hold 中的旧回复
                                        pending_reply = "\n".join(priv)
                                        reply_at = time.time()
                            if pending_reply is not None:
                                now = time.time()
                                if st["last_owner_at"] > reply_at:
                                    # 回复写好后又来新消息：等 agent 更新回复，
                                    # 超时丢弃旧回复，避免答非所问
                                    if now - st["last_owner_at"] >= INTERRUPT_WAIT:
                                        print("drop stale reply (interrupted):",
                                              pending_reply, flush=True)
                                        pending_reply = None
                                elif now - reply_at >= REPLY_HOLD:
                                    await send_private(ws, OWNER_QQ, pending_reply)
                                    print("sent:", pending_reply, flush=True)
                                    pending_reply = None
                                    # 已回答：清状态，防重复提交/重复回答
                                    st["pending"] = []
                                    st["superseded"] = []
                                    st["awaiting"] = None
                        except Exception as e:  # noqa: BLE001 - 桥接要常驻
                            print("cmd error", e, flush=True)
                        await asyncio.sleep(0.3)

                tasks = [asyncio.create_task(watch_cmd()),
                         asyncio.create_task(collector())]
                try:
                    async for raw in ws:
                        ev = json.loads(raw)
                        if ev.get("post_type") != "message":
                            continue
                        msg = ev.get("raw_message", "")
                        if ev.get("user_id") == OWNER_QQ:
                            print("recv:", msg, flush=True)
                            await on_owner_msg(msg)
                        else:
                            # 非主人消息只记录、不回复（按需改成直接忽略）
                            append_queue({"ts": time.time(),
                                          "user_id": ev.get("user_id"),
                                          "msg": msg})
                            append_alert(ev.get("user_id"), msg)
                finally:
                    for t in tasks:
                        t.cancel()
        except Exception as e:  # noqa: BLE001 - 断线自动重连
            print("reconnect in 3s:", e, flush=True)
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
