#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PTT new-post notifications (Render Web Service + Standalone version)
Includes a robust HTTP server supporting both GET and HEAD for UptimeRobot keep-alive.
"""

import argparse
import datetime
import gzip
import html
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import os
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------- settings --

DISCORD_WEBHOOK_URL = ""
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID = ""
CHECK_INTERVAL_SECONDS = 60

# ------------------------------------------------------------------- rules --

BOARDS = ["e-shopping", "Lifeismoney", "PC_Shopping", "Storage_Zone"]
FILTERED_BOARDS = {"PC_Shopping", "Storage_Zone"}
MAX_POSTS_PER_RUN = 20
MAX_SEEN = 400

TIER_B_KEYWORDS = [
    "標錯", "錯標", "标错", "標價錯誤", "價格錯誤", "價錢錯誤", "打錯價",
    "bug", "系統錯誤", "系統出包", "出包", "漏洞", "疑似", "破盤",
    "1折", "2折", "0元", "1元", "少一個0", "少打一個0", "黑五",
    "black friday", "黑色星期五"
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(SCRIPT_DIR, "ptt_seen.json")

# Runtime status for health check & 429 cooldown
RUNTIME_STATUS = {
    "started_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "last_check": "never",
    "last_posts_count": 0,
    "last_discord_status": "idle",
    "discord_cooldown_until": 0.0,
}
PROCESS_SEEDED = False


def log(message):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (now, message), flush=True)


def clean_text(raw):
    text = re.sub(r"<[^>]+>", "", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def fetch_board(board):
    url = "https://www.ptt.cc/bbs/%s/index.html" % board
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Cookie": "over18=1",
            "Accept-Encoding": "gzip",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            raw = res.read()
            if res.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw.decode("utf-8", errors="replace")
    except Exception as exc:
        log("%s 抓取失敗: %s" % (board, exc))
    return None


def parse_board(board, content):
    posts = []
    chunks = content.split('<div class="r-ent">')
    for chunk in chunks[1:]:
        title_match = re.search(r'<div class="title">(.*?)</div>', chunk, re.S)
        if not title_match:
            continue
        link_match = re.search(
            r'<a\s+href="([^"]+)">(.*?)</a>', title_match.group(1), re.S
        )
        if not link_match:
            continue
        href = link_match.group(1).strip()
        title = clean_text(link_match.group(2))
        if not href.startswith("/bbs/") or not title:
            continue
        author_match = re.search(r'<div class="author">(.*?)</div>', chunk, re.S)
        date_match = re.search(r'<div class="date">(.*?)</div>', chunk, re.S)
        nrec_match = re.search(r'<div class="nrec">(.*?)</div>', chunk, re.S)
        posts.append(
            {
                "key": board + "|" + href,
                "board": board,
                "title": title,
                "author": clean_text(author_match.group(1)) if author_match else "",
                "date": clean_text(date_match.group(1)) if date_match else "",
                "push": clean_text(nrec_match.group(1)) if nrec_match else "",
                "url": "https://www.ptt.cc" + href,
            }
        )
    return posts


def tier_of(title):
    lowered = title.lower()
    for kw in TIER_B_KEYWORDS:
        if kw.lower() in lowered:
            return "B"
    return "A"


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return {"seen": [], "seeded": False}
    if not isinstance(state, dict):
        return {"seen": [], "seeded": False}
    seen = state.get("seen") or []
    if not isinstance(seen, list):
        seen = []
    return {"seen": seen, "seeded": bool(state.get("seeded"))}


def save_state(state):
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_PATH)


def _parse_retry_after(exc, body_text):
    header_val = None
    if getattr(exc, "headers", None):
        header_val = exc.headers.get("Retry-After") or exc.headers.get("X-RateLimit-Reset-After")
    if header_val:
        try:
            return float(header_val)
        except ValueError:
            pass
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict) and "retry_after" in parsed:
            return float(parsed["retry_after"])
    except Exception:
        pass
    return None


def send_discord(webhook_url, text, max_retries=3):
    if not webhook_url:
        return True, ""

    now = time.time()
    cooldown_until = RUNTIME_STATUS["discord_cooldown_until"]
    if now < cooldown_until:
        remain = int(cooldown_until - now)
        msg = "Discord 限流冷卻中，略過發送（剩餘 %d 秒）" % remain
        RUNTIME_STATUS["last_discord_status"] = msg
        return False, msg

    payload = {"content": text}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "PTT-Notifier/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                RUNTIME_STATUS["last_discord_status"] = "ok (%s)" % datetime.datetime.now().strftime("%H:%M:%S")
                return True, ""
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if exc.code == 429:
                retry_after = _parse_retry_after(exc, body)
                is_cf_block = "1015" in body or "cloudflare" in body.lower() or (retry_after is not None and retry_after > 30)
                if not is_cf_block and retry_after is not None and attempt < max_retries:
                    wait_sec = min(max(retry_after, 1.0) + 0.5, 30.0)
                    log("Discord 429 限流，等待 %.1f 秒後重試 (%d/%d)..." % (wait_sec, attempt, max_retries))
                    time.sleep(wait_sec)
                    continue
                cooldown = min(max(retry_after or 180.0, 60.0), 600.0)
                RUNTIME_STATUS["discord_cooldown_until"] = time.time() + cooldown
                detail = "Cloudflare/共享IP 429" if is_cf_block else "HTTP 429"
                err = "Discord 發送失敗 (%s，Retry-After=%s，冷卻 %d 秒)" % (detail, retry_after, int(cooldown))
                RUNTIME_STATUS["last_discord_status"] = err
                return False, err
            err = "Discord 發送失敗: HTTP %s %s" % (exc.code, body.strip()[:120])
            RUNTIME_STATUS["last_discord_status"] = err
            return False, err
        except Exception as exc:
            err = "Discord 發送失敗: %s" % exc
            RUNTIME_STATUS["last_discord_status"] = err
            return False, err

    return False, "Discord 發送失敗: 超過重試次數"


def send_telegram(token, chat_id, text):
    if not token or not chat_id:
        return True, ""
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    payload = {"chat_id": chat_id, "text": text}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "PTT-Notifier/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return True, ""
    except Exception as exc:
        return False, "Telegram 發送失敗: %s" % exc


def format_post_messages(post, tier, part=None):
    if tier == "B":
        head_dc = "🚨 **錯價/神券警報**【%s】%s" % (post["board"], post["title"])
        head_tg = "🚨 錯價警報【%s】%s" % (post["board"], post["title"])
        if part in (2, 3):
            head_dc += f"（第 {part} 則）"
            head_tg += f"（第 {part} 則）"
    else:
        head_dc = "📢 **【%s】** %s" % (post["board"], post["title"])
        head_tg = "【%s】%s" % (post["board"], post["title"])

    meta = " ".join(p for p in [post["author"], post["date"]] if p)
    if post["push"]:
        meta = (meta + " | " if meta else "") + "推文: " + post["push"]

    msg_dc = "\n".join(filter(None, [head_dc, meta, post["url"]]))
    msg_tg = "\n".join(filter(None, [head_tg, meta, post["url"]]))
    return msg_dc, msg_tg


def chunk_messages(messages, max_len=1900, sep="\n\n"):
    chunks = []
    current = ""
    for msg in messages:
        if not current:
            current = msg
        elif len(current) + len(sep) + len(msg) <= max_len:
            current += sep + msg
        else:
            chunks.append(current)
            current = msg
    if current:
        chunks.append(current)
    return chunks


def broadcast(post, tier, dc_url, tg_token, tg_chat, part=None):
    msg_dc, msg_tg = format_post_messages(post, tier, part)

    if dc_url:
        ok, err = send_discord(dc_url, msg_dc)
        if not ok:
            log(err)

    if tg_token and tg_chat:
        ok, err = send_telegram(tg_token, tg_chat, msg_tg)
        if not ok:
            log(err)


def run_once(dc_url, tg_token, tg_chat):
    global PROCESS_SEEDED
    state = load_state()
    seen_set = set(state["seen"])

    current_posts = []
    ordered_keys = []
    for board in BOARDS:
        content = fetch_board(board)
        if content is None:
            continue
        for post in parse_board(board, content):
            if post["key"] not in ordered_keys:
                ordered_keys.append(post["key"])
                current_posts.append(post)

    RUNTIME_STATUS["last_check"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    RUNTIME_STATUS["last_posts_count"] = len(current_posts)

    if not current_posts:
        return 0

    merged = list(dict.fromkeys(list(state["seen"]) + ordered_keys))
    new_state = {"seen": merged[-MAX_SEEN:], "seeded": True}

    # Render 重啟時本地檔案會退回 Git 舊版 ptt_seen.json，若不先同步會瞬間連發 20 篇撞 429
    is_cloud = bool(os.environ.get("PORT"))
    has_overlap = any(k in seen_set for k in ordered_keys)
    if (not state["seeded"] and not seen_set) or (is_cloud and not PROCESS_SEEDED) or (not has_overlap):
        PROCESS_SEEDED = True
        save_state(new_state)
        log("啟動初始化完成：已同步當前 %d 篇貼文（略過舊文避免洗版與 429）" % len(current_posts))
        return 0

    PROCESS_SEEDED = True
    new_posts = [p for p in current_posts if p["key"] not in seen_set]
    save_state(new_state)

    if not new_posts:
        return 0

    tier_a_dc = []
    tier_a_tg = []
    tier_b_posts = []
    notified = 0
    for post in new_posts:
        tier = tier_of(post["title"])
        if post["board"] in FILTERED_BOARDS and tier != "B":
            continue
        if notified >= MAX_POSTS_PER_RUN:
            break
        notified += 1

        if tier == "B":
            tier_b_posts.append(post)
        else:
            msg_dc, msg_tg = format_post_messages(post, tier)
            tier_a_dc.append(msg_dc)
            tier_a_tg.append(msg_tg)

    sent = 0
    # 一般新文合併發送，大幅降低 Discord 請求頻率
    if tier_a_dc and dc_url:
        for chunk in chunk_messages(tier_a_dc, max_len=1900):
            ok, err = send_discord(dc_url, chunk)
            if ok:
                sent += 1
            else:
                log(err)
            time.sleep(1.5)

    if tier_a_tg and tg_token and tg_chat:
        for chunk in chunk_messages(tier_a_tg, max_len=3800):
            ok, err = send_telegram(tg_token, tg_chat, chunk)
            if ok:
                sent += 1
            else:
                log(err)
            time.sleep(1.0)

    # 錯價/神券警報維持連發 3 次提醒
    for post in tier_b_posts:
        for part in (1, 2, 3):
            broadcast(post, "B", dc_url, tg_token, tg_chat, part)
            sent += 1
            if part < 3:
                time.sleep(2.5)
        time.sleep(1.5)

    log("發現 %d 篇新文（符合條件 %d 篇），已送出 %d 則訊息" % (len(new_posts), notified, sent))
    return sent


# ----------------------------------------------- Render HTTP Health Check --

class RobustHealthHandler(BaseHTTPRequestHandler):
    def _respond(self):
        status_line = (
            "OK - PTT Bot Alive\n"
            "started_at: %s\n"
            "last_check: %s\n"
            "last_posts: %d\n"
            "discord: %s\n"
        ) % (
            RUNTIME_STATUS["started_at"],
            RUNTIME_STATUS["last_check"],
            RUNTIME_STATUS["last_posts_count"],
            RUNTIME_STATUS["last_discord_status"],
        )
        msg = status_line.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(msg)))
        self.send_header("Connection", "close")
        self.end_headers()
        return msg

    def do_GET(self):
        msg = self._respond()
        try:
            self.wfile.write(msg)
        except Exception:
            pass

    def do_HEAD(self):
        self._respond()

    def log_message(self, format, *args):
        return


class ThreadingServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_http_server(port):
    server = ThreadingServer(("0.0.0.0", port), RobustHealthHandler)
    log("Web 健康檢查伺服器已啟動於 Port %d (支援 GET 與 HEAD 請求)" % port)
    server.serve_forever()


def monitor_loop(dc_url, tg_token, tg_chat, interval):
    log("PTT 監控核心已啟動，每 %d 秒巡視一次..." % interval)
    while True:
        try:
            run_once(dc_url, tg_token, tg_chat)
        except Exception as exc:
            log("巡視過程發生錯誤: %s" % exc)
        time.sleep(interval)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    dc_url = (os.environ.get("DISCORD_WEBHOOK_URL") or DISCORD_WEBHOOK_URL).strip()
    tg_token = (os.environ.get("PTT_TELEGRAM_TOKEN") or TELEGRAM_BOT_TOKEN).strip()
    tg_chat = (os.environ.get("PTT_TELEGRAM_CHAT_ID") or TELEGRAM_CHAT_ID).strip()

    interval_str = os.environ.get("CHECK_INTERVAL_SECONDS")
    try:
        interval = int(interval_str) if interval_str else CHECK_INTERVAL_SECONDS
    except ValueError:
        interval = CHECK_INTERVAL_SECONDS

    port_env = os.environ.get("PORT")
    if port_env:
        port = int(port_env)
        # 背景爬蟲執行緒
        t = threading.Thread(
            target=monitor_loop,
            args=(dc_url, tg_token, tg_chat, interval),
            daemon=True,
        )
        t.start()
        # 主執行緒伺服器響應 Render 與 UptimeRobot
        start_http_server(port)
    else:
        monitor_loop(dc_url, tg_token, tg_chat, interval)


if __name__ == "__main__":
    main()
