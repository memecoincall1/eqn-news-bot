#!/usr/bin/env python3
"""Bot Telegram: lấy tin từ EQN News (api.eqn.news), dịch sang tiếng Việt, đăng lên kênh.

Cài:   pip install requests deep-translator
Chạy:  TG_TOKEN=... TG_CHAT=-100... python3 eqn_bot.py

Biến môi trường:
  TG_TOKEN              token từ @BotFather (bắt buộc)
  TG_CHAT               id kênh -100xxxxxxxxxx hoặc @username (bắt buộc)
  EQN_CHANNEL           kênh nguồn, nhiều kênh cách nhau dấu phẩy: tradfi,cz (mặc định main)
  EQN_COIN              lọc theo coin, ví dụ BTC (tuỳ chọn)
  EQN_KEYWORDS          chỉ đăng tin chứa một trong các từ khoá này (tuỳ chọn)
  EQN_KEYWORD_CHANNELS  bộ lọc từ khoá chỉ áp dụng cho các kênh này, ví dụ tradfi
                        (để trống = áp dụng cho mọi kênh)
  EQN_EXCLUDE           bỏ tin chứa các từ này (tuỳ chọn)
  GEMINI_API_KEY        key Gemini free để dịch (tuỳ chọn)
  GEMINI_MODEL          model chính, mặc định gemini-3.6-flash
  GEMINI_FALLBACKS      model dự phòng, cách nhau dấu phẩy
  BATCH_SIZE            số tin dịch trong 1 lần gọi Gemini, mặc định 8
  POLL_SECONDS          chu kỳ hỏi API khi chạy liên tục, mặc định 15 giây
  RUN_ONCE=1            chạy một lượt rồi thoát (dùng cho GitHub Actions)
"""
import html
import json
import os
import re
import sys
import time

import requests

API = "https://api.eqn.news/public/v1/news"
TG_TOKEN = os.environ.get("TG_TOKEN")
TG_CHAT = os.environ.get("TG_CHAT")
CHANNELS = [c.strip() for c in os.environ.get("EQN_CHANNEL", "main").split(",") if c.strip()]
COIN = os.environ.get("EQN_COIN")
POLL = int(os.environ.get("POLL_SECONDS", "15"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_FALLBACKS = [m.strip() for m in os.environ.get(
    "GEMINI_FALLBACKS", "gemini-3.7-flash,gemini-3.8-flash").split(",") if m.strip()]
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "8"))
KEYWORDS = [k.strip() for k in os.environ.get("EQN_KEYWORDS", "").split(",") if k.strip()]
KEYWORD_CHANNELS = [k.strip() for k in os.environ.get("EQN_KEYWORD_CHANNELS", "").split(",") if k.strip()]
EXCLUDE = [k.strip() for k in os.environ.get("EQN_EXCLUDE", "").split(",") if k.strip()]
RUN_ONCE = os.environ.get("RUN_ONCE") == "1"
STATE_FILE = "state.json"

if not TG_TOKEN or not TG_CHAT:
    sys.exit("Thiếu TG_TOKEN hoặc TG_CHAT")


# ---------- Trạng thái (tin cuối đã xử lý của từng kênh) ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


# ---------- Lấy tin ----------
def fetch_news(channel, limit=20):
    params = {"channel": channel, "limit": limit}
    if COIN:
        params["coin"] = COIN
    r = requests.get(API, params=params, timeout=15)
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", "5")))
        return []
    r.raise_for_status()
    return r.json().get("items", [])


# ---------- Lọc tin quan trọng ----------
def _has_any(text, words):
    return any(re.search(r"\b" + re.escape(w) + r"\b", text, re.I) for w in words)


def is_important(item, channel):
    text = f"{item.get('en') or ''} {item.get('zh') or ''}"
    if EXCLUDE and _has_any(text, EXCLUDE):
        return False
    if KEYWORDS and (not KEYWORD_CHANNELS or channel in KEYWORD_CHANNELS):
        return _has_any(text, KEYWORDS)
    return True


# ---------- Dịch ----------
def gemini_translate(texts):
    """Dịch cả danh sách bằng 1 lần gọi Gemini. Trả None nếu không dịch được."""
    if not GEMINI_KEY:
        return None
    prompt = (
        "Dịch các tin tức tài chính/crypto sau sang tiếng Việt tự nhiên. Giữ nguyên mã coin, "
        "số liệu, tên riêng, ký tự '•' và xuống dòng. "
        f"Đầu vào là JSON array gồm {len(texts)} chuỗi. Chỉ trả về JSON array gồm đúng "
        f"{len(texts)} chuỗi đã dịch, cùng thứ tự.\n\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    models = [GEMINI_MODEL] + [m for m in GEMINI_FALLBACKS if m != GEMINI_MODEL]
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(3):
            try:
                r = requests.post(
                    url,
                    headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                    timeout=60,
                )
                if r.status_code == 429:
                    print("Gemini hết quota, chuyển sang bộ dịch dự phòng")
                    return None
                if r.status_code in (500, 502, 503, 504):
                    print(f"Gemini {model} bận ({r.status_code}), thử lại...")
                    time.sleep(2 * (attempt + 1))
                    continue
                r.raise_for_status()
                raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                out = json.loads(raw)
                if isinstance(out, list) and len(out) == len(texts):
                    return [str(x).strip() for x in out]
                print("Gemini trả sai định dạng, thử model khác")
                break
            except Exception as e:
                print(f"Dịch lỗi với {model}:", e)
                break
    return None


def free_translate(texts):
    """Dự phòng: Google Translate miễn phí qua thư viện deep-translator (không chính thức)."""
    try:
        from deep_translator import GoogleTranslator
    except ImportError:
        return None
    tr = GoogleTranslator(source="auto", target="vi")
    out = []
    for t in texts:
        try:
            out.append(tr.translate(t) or t)
        except Exception as e:
            print("Bộ dịch dự phòng lỗi:", e)
            out.append(t)
    return out


def translate_all(texts):
    out = []
    for i in range(0, len(texts), BATCH_SIZE):
        chunk = texts[i:i + BATCH_SIZE]
        res = gemini_translate(chunk)
        if res is None:
            res = free_translate(chunk)
        out.extend(res if res is not None else chunk)
    return out


# ---------- Soạn tin và gửi Telegram ----------
def build_body(item):
    title = item.get("en") or item.get("zh") or ""
    ai = item.get("ai") or {}
    points = (ai.get("summary") or {}).get("points") or []
    pts = [p.get("en", "") for p in points if p.get("en")]
    return title + ("\n" + "\n".join("• " + p for p in pts) if pts else "")


def format_message(item, body_vi):
    head, _, rest = body_vi.partition("\n")
    lines = [f"📰 <b>{html.escape(head)}</b>"]
    if rest.strip():
        lines.append(html.escape(rest.strip()))
    coins = item.get("coins") or []
    if coins:
        lines.append(" ".join(f"#{c}" for c in coins))
    if item.get("url"):
        lines.append(f'<a href="{html.escape(item["url"])}">Xem chi tiết</a>')
    return "\n\n".join(lines)


def send_telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={
            "chat_id": TG_CHAT,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    if r.status_code == 429:
        wait = r.json().get("parameters", {}).get("retry_after", 5)
        time.sleep(wait + 1)
        return send_telegram(text)
    if not r.ok:
        print("Telegram lỗi:", r.status_code, r.text)
    return r.ok


# ---------- Một lượt xử lý ----------
def process(state):
    pending = []
    for ch in CHANNELS:
        items = fetch_news(ch)
        last = state.get(ch)
        if last is None:
            # Lần đầu với kênh này: ghi nhớ tin mới nhất, không gửi tin cũ
            state[ch] = max((i["no"] for i in items), default=0)
            print(f"Khởi tạo kênh {ch}, bắt đầu từ tin số {state[ch]}")
            continue
        for item in items:
            if item["no"] > last:
                pending.append((ch, item))
    if not pending:
        return

    pending.sort(key=lambda p: p[1]["no"])

    # Quyết định tin nào được gửi (lọc + chống trùng giữa các kênh)
    plan, seen = [], set()
    for ch, item in pending:
        send = item["no"] not in seen and is_important(item, ch)
        if send:
            seen.add(item["no"])
        plan.append((ch, item, send))

    # Dịch tất cả tin cần gửi trong 1 (hoặc vài) lần gọi
    to_send = [item for _, item, send in plan if send]
    translated = iter(translate_all([build_body(i) for i in to_send]) if to_send else [])

    blocked = set()  # kênh có tin gửi lỗi -> không đẩy mốc qua tin đó
    for ch, item, send in plan:
        if send:
            ok = send_telegram(format_message(item, next(translated)))
            time.sleep(1)  # tránh bị Telegram giới hạn tốc độ
            if not ok:
                blocked.add(ch)
        if ch not in blocked:
            state[ch] = max(state.get(ch, 0), item["no"])


def main():
    state = load_state()
    while True:
        try:
            process(state)
            save_state(state)
        except Exception as e:
            print("Lỗi vòng lặp:", e)
            save_state(state)
        if RUN_ONCE:
            break
        time.sleep(POLL)


if __name__ == "__main__":
    main()
