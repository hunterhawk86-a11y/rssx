"""X -> Telegram bot.

Bitta X akkauntning yangi postlarini rasmiy X API orqali o'qiydi va
Telegram guruhga yoki botning o'zi bilan chatga yuboradi: matn, rasm, video
va asl postga havola. Bot qo'shilgan guruhni yoki /start bosilgan chatni
o'zi eslab qoladi.

Qo'shimcha kutubxona kerak emas: faqat Python 3.9+.

GitHub'da:  python3 bot.py --bir-marta
    Bir marta tekshirib chiqib ketadi (GitHub uni har 10 daqiqada ishga tushiradi).
    Kalitlar GitHub "Secrets" dan keladi, holat holat.json fayliga yoziladi.
Kompyuterda:  python3 bot.py
    To'xtovsiz ishlaydi, kalitlar sozlamalar.txt faylidan o'qiladi.
"""

from __future__ import annotations

import html
import json
import logging
import re
import os
import subprocess
import sys
import time
from datetime import date
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSIYA = "2026-12-31 (tarjima + buyruqlar)"
BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "holat.json"
X_API = "https://api.x.com/2"
TG_API = "https://api.telegram.org"

CAPTION_LIMIT = 1024  # Telegram: rasm/video ostidagi matn chegarasi
TEXT_LIMIT = 4096  # Telegram: oddiy xabar chegarasi

log = logging.getLogger("x2tg")


# ------------------------------------------------------------------ sozlamalar
def load_settings_file(path: Path) -> None:
    """sozlamalar.txt dagi KALIT=qiymat qatorlarini o'qiydi."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class Settings:
    def __init__(self) -> None:
        self.x_token = os.getenv("X_BEARER_TOKEN", "").strip()
        # Ixtiyoriy: boshlang'ich akkaunt. Qolganini Telegram'da /qosh bilan qo'shasiz.
        self.x_username = clean_username(os.getenv("X_USERNAME", "")) or ""
        self.tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        # Bo'sh bo'lsa: bot /start bosilgan yoki qo'shilgan guruh/chatni o'zi eslab qoladi
        self.tg_chat = (os.getenv("TELEGRAM_CHAT") or os.getenv("TELEGRAM_KANAL") or "").strip()
        self.minutes = max(1.0, _float(os.getenv("TEKSHIRISH_DAQIQA", "5"), 5.0))
        self.include_replies = os.getenv("JAVOBLARNI_HAM", "0") == "1"
        self.include_reposts = os.getenv("REPOSTLARNI_HAM", "0") == "1"
        self.first_send_last = os.getenv("BIRINCHI_SAFAR_OXIRGISINI_YUBOR", "1") == "1"
        self.link_text = os.getenv("HAVOLA_MATNI", "X'dagi asl post").strip() or "X'dagi asl post"
        # Tarjima tili ("uz" = o'zbekcha lotin). "0" yoki "yoq" qilsangiz tarjima o'chadi.
        lang = os.getenv("TARJIMA_TILI", "uz").strip().lower()
        self.translate_to = "" if lang in ("", "0", "yoq", "yo'q", "no") else lang

        if self.tg_chat and not self.tg_chat.lstrip("-").isdigit() and not self.tg_chat.startswith("@"):
            self.tg_chat = "@" + self.tg_chat

    def problems(self) -> list[str]:
        out = []
        if not self.x_token:
            out.append("X_BEARER_TOKEN to'ldirilmagan")
        if not self.tg_token:
            out.append("TELEGRAM_BOT_TOKEN to'ldirilmagan")
        return out


MAX_ACCOUNTS = 20
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def clean_username(raw: str) -> str | None:
    """"@kunuz", "kunuz" yoki "https://x.com/kunuz" -> "kunuz". Noto'g'ri bo'lsa None."""
    name = (raw or "").strip()
    name = re.sub(r"^(https?://)?(www\.)?(x|twitter)\.com/", "", name, flags=re.I)
    name = name.split("/")[0].split("?")[0].lstrip("@").strip()
    return name if _USERNAME_RE.match(name) else None


def _float(value: str, default: float) -> float:
    try:
        return float(value.replace(",", "."))
    except ValueError:
        return default


# ------------------------------------------------------------------ holat (oxirgi post)
def load_state() -> dict:
    state: dict = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("holat.json o'qilmadi, yangidan boshlanadi")
    # Eski (bitta akkauntli) holatni yangi ko'rinishga o'tkazish
    if "username" in state:
        name = state.pop("username")
        acc = {"nom": name}
        for old, new in (("user_id", "user_id"), ("last_id", "last_id")):
            if old in state:
                acc[new] = state.pop(old)
        state.setdefault("akkauntlar", {})[name.lower()] = acc
        state.setdefault("boshlangich", name.lower())
    state.setdefault("akkauntlar", {})
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ------------------------------------------------------------------ HTTP
class HttpError(Exception):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body
        self.url = url


def http_request(method: str, url: str, headers: dict | None = None, data: dict | None = None,
                 timeout: float = 30) -> dict:
    """JSON so'rov yuboradi va JSON javob qaytaradi. Sinovlarda almashtiriladi."""
    body = None
    headers = dict(headers or {})
    headers.setdefault("User-Agent", "x-telegram-bot/1.0")
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode("utf-8", "replace"), url) from None
    return json.loads(raw) if raw else {}


# ------------------------------------------------------------------ X API
class XClient:
    def __init__(self, token: str):
        self.headers = {"Authorization": f"Bearer {token}"}

    def get(self, path: str, params: dict) -> dict:
        url = f"{X_API}{path}?{urllib.parse.urlencode(params)}"
        return http_request("GET", url, headers=self.headers)

    def user_id(self, username: str) -> str | None:
        """Akkaunt nomidan ID topadi (bir marta, keyin holat.json da saqlanadi).
        Akkaunt topilmasa None qaytaradi."""
        try:
            data = self.get(f"/users/by/username/{urllib.parse.quote(username)}", {})
        except HttpError as e:
            if e.status in (400, 404):
                return None
            raise
        if "data" not in data:
            return None
        return data["data"]["id"]

    def new_posts(self, user_id: str, since_id: str | None, settings: Settings,
                  max_results: int = 20, max_pages: int = 3) -> list[dict]:
        """since_id dan keyingi postlarni (eskidan yangiga) qaytaradi.
        Har bir post: dict(id, text, media=[...]) ko'rinishida."""
        params = {
            "max_results": str(max_results),
            "tweet.fields": "created_at,entities,attachments,note_tweet,referenced_tweets",
            "expansions": "attachments.media_keys",
            "media.fields": "type,url,preview_image_url,variants",
        }
        exclude = []
        if not settings.include_replies:
            exclude.append("replies")
        if not settings.include_reposts:
            exclude.append("retweets")
        if exclude:
            params["exclude"] = ",".join(exclude)
        if since_id:
            params["since_id"] = since_id

        posts: list[dict] = []
        for _ in range(max_pages):
            data = self.get(f"/users/{user_id}/tweets", params)
            media_by_key = {m["media_key"]: m for m in data.get("includes", {}).get("media", [])}
            for tw in data.get("data", []) or []:
                posts.append(parse_post(tw, media_by_key))
            token = data.get("meta", {}).get("next_token")
            if not token or not since_id:
                break  # birinchi ishga tushishda faqat bitta sahifa
            params["pagination_token"] = token
        posts.sort(key=lambda p: int(p["id"]))
        return posts


def parse_post(tw: dict, media_by_key: dict) -> dict:
    note = tw.get("note_tweet") or {}
    text = note.get("text") or tw.get("text", "")
    entities = note.get("entities") or tw.get("entities") or {}

    media = []
    for key in (tw.get("attachments") or {}).get("media_keys", []):
        m = media_by_key.get(key)
        if not m:
            continue
        if m.get("type") == "photo" and m.get("url"):
            media.append({"type": "photo", "url": m["url"]})
        elif m.get("type") in ("video", "animated_gif"):
            mp4 = [v for v in m.get("variants", []) if v.get("content_type") == "video/mp4"]
            if mp4:
                best = max(mp4, key=lambda v: v.get("bit_rate", 0))
                kind = "animation" if m["type"] == "animated_gif" else "video"
                media.append({"type": kind, "url": best["url"],
                              "preview": m.get("preview_image_url")})
            elif m.get("preview_image_url"):
                media.append({"type": "photo", "url": m["preview_image_url"]})

    # t.co qisqa havolalarni asl manzilga almashtiramiz, rasm/video havolasini olib tashlaymiz
    for u in entities.get("urls", []) or []:
        short = u.get("url")
        if not short:
            continue
        if u.get("media_key") or "/photo/" in u.get("expanded_url", "") \
                or "/video/" in u.get("expanded_url", ""):
            text = text.replace(short, "")
        else:
            text = text.replace(short, u.get("expanded_url") or short)

    is_repost = any(r.get("type") == "retweeted" for r in tw.get("referenced_tweets", []) or [])
    return {"id": tw["id"], "text": html.unescape(text).strip(), "media": media,
            "is_repost": is_repost}


# ------------------------------------------------------------------ tarjima
# Google Tarjimonning kalitsiz, bepul manzili. Bu RASMIY emas: Google uni istalgan
# payt cheklashi mumkin. Ishlamasa, post tarjimasiz (faqat asl matn) yuboriladi.
TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
TRANSLATE_MAX = 4500  # juda uzun matnning faqat boshi tarjima qilinadi


def translate_request(text: str, target: str) -> str:
    """Google'ga so'rov yuboradi va javob matnini qaytaradi. Sinovlarda almashtiriladi."""
    query = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": target, "dt": "t"})
    body = urllib.parse.urlencode({"q": text}).encode("utf-8")
    req = urllib.request.Request(f"{TRANSLATE_URL}?{query}", data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def _only_links_and_tags(text: str) -> bool:
    rest = re.sub(r"https?://\S+|[@#]\w+", "", text)
    return not re.search(r"[^\W\d_]{2,}", rest)


def translate(text: str, target: str) -> str | None:
    """Matnni tarjima qiladi. Kerak bo'lmasa yoki ishlamasa None qaytaradi."""
    text = (text or "").strip()
    if not target or not text or _only_links_and_tags(text):
        return None
    part = text[:TRANSLATE_MAX]
    attempts = 3
    for attempt in range(attempts):
        try:
            data = json.loads(translate_request(part, target))
            source = data[2] if len(data) > 2 else None
            if source and str(source).lower().startswith(target):
                return None  # matn allaqachon shu tilda
            result = "".join(seg[0] for seg in (data[0] or []) if seg and seg[0]).strip()
            if not result or result.lower() == part.lower():
                return None
            if len(text) > TRANSLATE_MAX:
                result += " ..."
            return result
        except Exception as e:  # noqa: BLE001
            last = attempt == attempts - 1
            log.warning("Tarjima ishlamadi (%s). %s", _short(e)[:120],
                        "Post tarjimasiz yuboriladi." if last else "Yana urinib ko'ramiz.")
            if not last:
                time.sleep(3 + 4 * attempt)
    return None


# ------------------------------------------------------------------ Telegram
class TelegramClient:
    def __init__(self, token: str, chat: str = ""):
        self.base = f"{TG_API}/bot{token}"
        self.chat = chat
        self.on_migrate = None  # guruh "supergroup"ga aylansa, yangi ID shu yerga beriladi

    def api(self, method: str, payload: dict, timeout: float = 60) -> dict:
        data = http_request("POST", f"{self.base}/{method}", data=payload, timeout=timeout)
        if not data.get("ok"):
            raise RuntimeError(f"Telegram xatosi: {data}")
        return data

    def call(self, method: str, payload: dict) -> dict:
        for attempt in range(3):
            try:
                data = http_request("POST", f"{self.base}/{method}",
                                    data={"chat_id": self.chat, **payload}, timeout=120)
            except HttpError as e:
                if e.status == 429:
                    wait = _retry_after(e.body)
                    log.warning("Telegram: juda tez, %s soniya kutamiz", wait)
                    time.sleep(wait)
                    continue
                new_id = _migrate_id(e.body)
                if new_id:
                    log.info("Guruh yangilandi, yangi ID: %s", new_id)
                    self.chat = new_id
                    if self.on_migrate:
                        self.on_migrate(new_id)
                    continue
                raise
            if not data.get("ok"):
                raise RuntimeError(f"Telegram xatosi: {data}")
            return data
        raise RuntimeError("Telegram bir necha marta 'kuting' dedi")

    def send_post(self, post: dict, username: str, link_text: str) -> None:
        link = f"https://x.com/{username}/status/{post['id']}"
        footer = f'\n\n<a href="{link}">{html.escape(link_text, quote=False)}</a>'
        body = html.escape(post["text"], quote=False)
        if post.get("tarjima"):
            body += "\n\n———\n🇺🇿 Tarjima:\n" + html.escape(post["tarjima"], quote=False)
        media = post["media"]

        if not media:
            self._send_text(body, footer)
            return

        caption = body + footer
        caption_fits = len(html.unescape(body)) + len(link_text) + 2 <= CAPTION_LIMIT
        try:
            if len(media) == 1:
                m = media[0]
                method = {"photo": "sendPhoto", "video": "sendVideo",
                          "animation": "sendAnimation"}[m["type"]]
                payload = {m["type"]: m["url"], "parse_mode": "HTML"}
                if caption_fits:
                    payload["caption"] = caption
                self.call(method, payload)
            else:
                group = []
                for i, m in enumerate(media[:10]):
                    t = "video" if m["type"] in ("video", "animation") else "photo"
                    item = {"type": t, "media": m["url"]}
                    if i == 0 and caption_fits:
                        item["caption"] = caption
                        item["parse_mode"] = "HTML"
                    group.append(item)
                self.call("sendMediaGroup", {"media": group})
        except (HttpError, RuntimeError) as e:
            # Masalan video juda katta bo'lsa (Telegram havoladan 20 MB gacha oladi)
            log.warning("Rasm/video yuborilmadi (%s). Matn va havola yuboriladi.", _short(e))
            self._send_text(body + "\n\n(Rasm yoki video X'dagi postda)", footer)
            return
        if not caption_fits:
            self._send_text(body, footer)

    def _send_text(self, body: str, footer: str) -> None:
        room = TEXT_LIMIT - len(footer) - 3
        if len(body) > room:
            body = body[:room].rsplit(" ", 1)[0] + "..."
            body = _fix_cut_entity(body)
        self.call("sendMessage", {"text": body + footer, "parse_mode": "HTML",
                                  "link_preview_options": {"is_disabled": True}})


def _fix_cut_entity(text: str) -> str:
    """Kesilgan joyda yarim qolgan &amp; kabi belgini olib tashlaydi."""
    amp = text.rfind("&")
    if amp != -1 and ";" not in text[amp:]:
        return text[:amp] + "..."
    return text


def _migrate_id(body: str) -> str | None:
    try:
        new_id = json.loads(body).get("parameters", {}).get("migrate_to_chat_id")
    except (ValueError, AttributeError):
        return None
    return str(new_id) if new_id else None


# ------------------------------------------------------------------ qaysi chatga yuborish
HELP_TEXT = (
    "Buyruqlar (faqat bot egasi uchun):\n"
    "/qosh kunuz - X akkauntni kuzatishga qo'shish\n"
    "/ochir kunuz - kuzatishdan olib tashlash\n"
    "/royxat - kuzatilayotgan akkauntlar\n"
    "/shu_yerga - postlar shu chatga kelsin\n"
    "/yordam - shu ro'yxat\n\n"
    "O'zgarishlar 10 daqiqa ichida kuchga kiradi."
)
BOT_COMMANDS = [
    {"command": "qosh", "description": "X akkaunt qo'shish: /qosh kunuz"},
    {"command": "ochir", "description": "Akkauntni olib tashlash: /ochir kunuz"},
    {"command": "royxat", "description": "Kuzatilayotgan akkauntlar"},
    {"command": "shu_yerga", "description": "Postlar shu chatga kelsin"},
    {"command": "yordam", "description": "Buyruqlar ro'yxati"},
]


def _say(tg: TelegramClient, chat_id, text: str) -> None:
    try:
        tg.api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception as e:  # noqa: BLE001
        log.warning("Javob yuborilmadi: %s", _short(e))


def account_list_text(state: dict) -> str:
    accs = state.get("akkauntlar", {})
    if not accs:
        return "Hozircha hech qaysi akkaunt kuzatilmayapti. Qo'shish: /qosh kunuz"
    names = "\n".join(f"- @{a['nom']}" for a in accs.values())
    return f"Kuzatilayotgan akkauntlar ({len(accs)}):\n{names}"


def _set_target(tg: TelegramClient, state: dict, chat: dict, who: dict, how: str) -> None:
    state["tg_owner_id"] = str(who.get("id"))
    state["tg_chat_id"] = str(chat["id"])
    state["tg_chat_title"] = chat.get("title") or chat.get("first_name") or ""
    tg.chat = state["tg_chat_id"]
    log.info("Telegram ulandi (%s): %s", how, state["tg_chat_title"] or state["tg_chat_id"])
    text = "Ulandi! Kuzatilayotgan X akkauntlarning yangi postlari shu yerga keladi.\n\n"
    text += account_list_text(state) + "\n\n" + HELP_TEXT
    if chat.get("type") in ("group", "supergroup"):
        text += "\n\n" + group_hint(tg, state)
    _say(tg, state["tg_chat_id"], text)


def bot_username(tg: TelegramClient, state: dict) -> str:
    if not state.get("bot_nomi"):
        try:
            state["bot_nomi"] = tg.api("getMe", {}).get("result", {}).get("username", "")
        except Exception as e:  # noqa: BLE001
            log.warning("Bot nomi olinmadi: %s", _short(e))
    return state.get("bot_nomi", "")


def group_hint(tg: TelegramClient, state: dict) -> str:
    name = bot_username(tg, state)
    example = f"/qosh@{name} kunuz" if name else "/qosh@bot_nomi kunuz"
    return ("Guruhda Telegram bot nomisiz yozilgan buyruqni botga bermasligi mumkin. "
            f"Shuning uchun guruhda bunday yozing: {example}\n"
            "Yoki buyruqni bot bilan shaxsiy chatda yozing: postlar baribir shu guruhga keladi.")


def _handle_command(tg: TelegramClient, state: dict, msg: dict, cmd: str, args: list[str]) -> bool:
    """Egasining buyrug'ini bajaradi. Chat o'zgarsa True."""
    chat_id = msg["chat"]["id"]
    accs = state.setdefault("akkauntlar", {})
    if cmd in ("/yordam", "/help"):
        text = HELP_TEXT
        if msg["chat"].get("type") in ("group", "supergroup"):
            text += "\n\n" + group_hint(tg, state)
        _say(tg, chat_id, text)
    elif cmd == "/royxat":
        _say(tg, chat_id, account_list_text(state))
    elif cmd == "/shu_yerga":
        _set_target(tg, state, msg["chat"], msg.get("from", {}), "/shu_yerga")
        return True
    elif cmd == "/qosh":
        if not args:
            _say(tg, chat_id, "Akkaunt nomini yozing, masalan: /qosh kunuz")
            return False
        added, bad, had = [], [], []
        for raw in args:
            name = clean_username(raw)
            if not name:
                bad.append(raw)
            elif name.lower() in accs:
                had.append(name)
            elif len(accs) >= MAX_ACCOUNTS:
                bad.append(f"{raw} (ko'pi bilan {MAX_ACCOUNTS} ta akkaunt)")
            else:
                accs[name.lower()] = {"nom": name}
                added.append(name)
        lines = []
        if added:
            lines.append("Qo'shildi: " + ", ".join("@" + n for n in added)
                         + ". Kuzatish 10 daqiqa ichida boshlanadi.")
        if had:
            lines.append("Allaqachon ro'yxatda: " + ", ".join("@" + n for n in had))
        if bad:
            lines.append("Noto'g'ri nom: " + ", ".join(bad))
        _say(tg, chat_id, "\n".join(lines))
    elif cmd == "/ochir":
        if not args:
            _say(tg, chat_id, "Akkaunt nomini yozing, masalan: /ochir kunuz")
            return False
        removed, missing = [], []
        for raw in args:
            name = clean_username(raw) or raw
            if accs.pop(name.lower(), None) is not None:
                removed.append(name)
            else:
                missing.append(name)
        lines = []
        if removed:
            lines.append("Olib tashlandi: " + ", ".join("@" + n for n in removed))
        if missing:
            lines.append("Ro'yxatda yo'q: " + ", ".join("@" + n for n in missing))
        _say(tg, chat_id, "\n".join(lines))
    return False


def check_telegram_updates(tg: TelegramClient, state: dict, wait_seconds: int = 0) -> bool:
    """Botga kelgan yangiliklarni o'qiydi.

    - Bot guruhga qo'shilsa yoki hali hech qayerga ulanmagan bo'lsa va /start bosilsa,
      o'sha chatni eslab qoladi.
    - Egasining /qosh, /ochir, /royxat, /shu_yerga buyruqlarini bajaradi.
    Chat o'zgargan bo'lsa True qaytaradi.

    Xavfsizlik: birinchi ulagan odam "egasi" bo'ladi. Buyruqlarni faqat u bera oladi."""
    payload = {"timeout": wait_seconds, "allowed_updates": ["message", "my_chat_member"]}
    if state.get("tg_offset"):
        payload["offset"] = state["tg_offset"]
    data = tg.api("getUpdates", payload, timeout=wait_seconds + 30)
    changed = False
    for upd in data.get("result", []):
        state["tg_offset"] = upd["update_id"] + 1
        owner = state.get("tg_owner_id")
        if "my_chat_member" in upd:
            m = upd["my_chat_member"]
            status = m.get("new_chat_member", {}).get("status")
            who = m.get("from", {})
            if m.get("chat", {}).get("type") in ("group", "supergroup") \
                    and status in ("member", "administrator"):
                if owner and str(who.get("id")) != owner:
                    log.info("Begona odam botni guruhga qo'shdi, e'tibor berilmadi.")
                    continue
                _set_target(tg, state, m["chat"], who, "guruhga qo'shildi")
                changed = True
            continue
        msg = upd.get("message")
        if not msg:
            continue
        new_id = msg.get("migrate_to_chat_id")
        if new_id and str(msg.get("chat", {}).get("id")) == str(state.get("tg_chat_id")):
            state["tg_chat_id"] = str(new_id)
            changed = True
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = [a.strip(",") for a in parts[1:] if a.strip(",")]
        who = msg.get("from", {})
        if cmd == "/start":
            if not state.get("tg_chat_id"):
                _set_target(tg, state, msg["chat"], who, "/start bosildi")
                changed = True
            elif str(who.get("id")) == owner:
                _say(tg, msg["chat"]["id"], account_list_text(state) + "\n\n" + HELP_TEXT)
            continue
        if not owner or str(who.get("id")) != owner:
            log.info("Begona odamning buyrug'i e'tiborsiz qoldirildi: %s", cmd)
            continue
        if _handle_command(tg, state, msg, cmd, args):
            changed = True
    if data.get("result"):
        save_state(state)
        # Telegram'ga "bularni o'qidim" deymiz, aks holda keyingi safar yana beradi
        try:
            tg.api("getUpdates", {"offset": state["tg_offset"], "limit": 1, "timeout": 0,
                                  "allowed_updates": ["message", "my_chat_member"]})
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram tasdiqlanmadi: %s", _short(e))
    if not state.get("buyruqlar_menyusi"):
        try:
            tg.api("setMyCommands", {"commands": BOT_COMMANDS})
            state["buyruqlar_menyusi"] = 1
        except Exception as e:  # noqa: BLE001
            log.warning("Buyruqlar menyusi o'rnatilmadi: %s", _short(e))
    return changed


def _retry_after(body: str) -> int:
    try:
        return int(json.loads(body).get("parameters", {}).get("retry_after", 5)) + 1
    except (ValueError, AttributeError):
        return 5


def _short(e: Exception) -> str:
    return str(e)[:200]


# ------------------------------------------------------------------ asosiy sikl
def explain_x_error(e: HttpError) -> str:
    if e.status == 401:
        return "X token noto'g'ri yoki eskirgan. X_BEARER_TOKEN ni tekshiring."
    if e.status == 402:
        return "X hisobida pul (kredit) tugagan yoki chegaraga yetilgan. console.x.com ni tekshiring."
    if e.status == 403:
        return ("X ruxsat bermadi. Kredit tugagan, sarf chegarasiga yetilgan yoki ilova sozlamasi "
                "noto'g'ri bo'lishi mumkin. console.x.com ni tekshiring. Javob: " + e.body[:200])
    if e.status == 429:
        return "X: so'rovlar juda ko'p. Bot biroz kutib, qayta urinadi."
    return f"X xatosi {e.status}: {e.body[:200]}"


def check_once(settings: Settings, x: XClient, tg: TelegramClient, state: dict) -> int:
    """Barcha akkauntlarni bir marta tekshiradi. Yuborilgan postlar sonini qaytaradi."""
    accs = state.setdefault("akkauntlar", {})
    # X_USERNAME (ixtiyoriy) faqat bir marta qo'shiladi: /ochir qilsangiz qaytib kelmaydi
    if settings.x_username and state.get("boshlangich") != settings.x_username.lower():
        state["boshlangich"] = settings.x_username.lower()
        accs.setdefault(settings.x_username.lower(), {"nom": settings.x_username})
        save_state(state)
    if not accs:
        log.info("Kuzatiladigan akkaunt yo'q. Telegram'da botga /qosh kunuz deb yozing.")
        return 0
    sent = 0
    for key in list(accs):
        sent += _check_account(settings, x, tg, state, key)
    return sent


def _check_account(settings: Settings, x: XClient, tg: TelegramClient, state: dict, key: str) -> int:
    acc = state["akkauntlar"][key]
    name = acc["nom"]
    if not acc.get("user_id"):
        log.info("X'da @%s akkauntini qidiryapman...", name)
        uid = x.user_id(name)
        if not uid:
            log.warning("@%s X'da topilmadi, ro'yxatdan olib tashlandi.", name)
            del state["akkauntlar"][key]
            save_state(state)
            _say(tg, tg.chat, f"@{name} X'da topilmadi, ro'yxatdan olib tashlandi. "
                              "Nomini tekshirib, qayta /qosh qiling.")
            return 0
        acc["user_id"] = uid
        save_state(state)

    since_id = acc.get("last_id")
    first_run = since_id is None
    posts = x.new_posts(acc["user_id"], since_id, settings, max_results=5 if first_run else 20)

    if first_run:
        if not posts:
            acc["last_id"] = "0"  # postlari yo'q: keyingi safar hammasi yangi
            save_state(state)
            log.info("@%s da hali post yo'q.", name)
            return 0
        newest = posts[-1]
        acc["last_id"] = newest["id"]
        save_state(state)
        if settings.first_send_last:
            newest["tarjima"] = translate(newest["text"], settings.translate_to)
            tg.send_post(newest, name, settings.link_text)
            log.info("@%s: birinchi tekshiruv, eng oxirgi post yuborildi.", name)
            return 1
        return 0

    sent = 0
    for post in posts:
        if post["is_repost"] and not settings.include_reposts:
            acc["last_id"] = post["id"]
            continue
        post["tarjima"] = translate(post["text"], settings.translate_to)
        tg.send_post(post, name, settings.link_text)
        acc["last_id"] = post["id"]
        save_state(state)  # har bir postdan keyin saqlaymiz: takror yuborilmasin
        sent += 1
        time.sleep(1)
    save_state(state)
    return sent


def run_forever(settings: Settings) -> None:
    x = XClient(settings.x_token)
    tg = TelegramClient(settings.tg_token)
    state = load_state()

    def remember_new_id(new_id: str) -> None:
        state["tg_chat_id"] = new_id
        save_state(state)

    tg.on_migrate = remember_new_id
    wait = settings.minutes * 60
    log.info("Bot ishlayapti: har %s daqiqada tekshiradi.", _num(settings.minutes))

    if settings.tg_chat:
        tg.chat = settings.tg_chat
    elif state.get("tg_chat_id"):
        tg.chat = state["tg_chat_id"]
        log.info("Postlar shu chatga boradi: %s", state.get("tg_chat_title") or tg.chat)
    else:
        log.info("Botni Telegram guruhingizga qo'shing yoki botga /start bosing. Kutyapman...")
        while not state.get("tg_chat_id"):
            try:
                check_telegram_updates(tg, state, wait_seconds=25)
            except HttpError as e:
                log.error("Telegram xatosi %s: %s", e.status, e.body[:200])
                if e.status == 401:
                    log.error("TELEGRAM_BOT_TOKEN noto'g'ri. sozlamalar.txt ni tekshiring.")
                time.sleep(30)
            except Exception as e:  # noqa: BLE001
                log.error("Telegramga ulanib bo'lmadi: %s", _short(e))
                time.sleep(30)

    while True:
        pause = wait
        try:
            if not settings.tg_chat:
                check_telegram_updates(tg, state)
            n = check_once(settings, x, tg, state)
            if n:
                log.info("%s ta yangi post yuborildi.", n)
            else:
                log.info("Yangi post yo'q.")
        except HttpError as e:
            if "api.x.com" in e.url:
                log.error(explain_x_error(e))
                if e.status in (401, 402, 403):
                    pause = max(wait, 30 * 60)  # pul behuda ketmasin
                elif e.status == 429:
                    pause = max(wait, 15 * 60)
            else:
                log.error("Telegram xatosi %s: %s", e.status, e.body[:300])
                log.error("Bot guruhda turganini tekshiring. Guruhdan chiqarilgan bo'lsa, "
                          "qayta qo'shing yoki botga /start bosing.")
        except urllib.error.URLError as e:
            log.error("Internetga ulanib bo'lmadi: %s. Keyinroq yana urinadi.", e.reason)
        except Exception as e:  # noqa: BLE001
            log.exception("Kutilmagan xato: %s", e)
        time.sleep(pause)


KEEPALIVE_DAYS = 20  # GitHub 60 kun o'zgarishsiz qolgan omborda jadvalni o'chiradi


def git_pull_latest() -> None:
    """GitHub'da: navbatda kutgan ish eski holat.json bilan ishlamasligi uchun
    ombordagi eng so'nggi holatni olib keladi."""
    if os.getenv("GITHUB_ACTIONS") != "true" or not (BASE_DIR / ".git").exists():
        return
    branch = os.getenv("GITHUB_REF_NAME", "")
    cmd = ["git", "pull", "--ff-only", "--quiet", "origin"] + ([branch] if branch else [])
    try:
        r = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            log.warning("Eng so'nggi holat olinmadi: %s", (r.stderr or r.stdout)[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("Eng so'nggi holat olinmadi: %s", _short(e))


def run_once(settings: Settings) -> int:
    """GitHub uchun: bir marta tekshiradi. Qaytaradi: 0 = yaxshi, 1 = siz tuzatishingiz kerak."""
    log.info("Bot versiyasi: %s", VERSIYA)
    git_pull_latest()
    x = XClient(settings.x_token)
    tg = TelegramClient(settings.tg_token)
    state = load_state()

    def remember_new_id(new_id: str) -> None:
        state["tg_chat_id"] = new_id
        save_state(state)

    tg.on_migrate = remember_new_id
    code = 0
    try:
        if settings.tg_chat:
            tg.chat = settings.tg_chat
        else:
            check_telegram_updates(tg, state)
            tg.chat = state.get("tg_chat_id", "")
        if not tg.chat:
            log.info("Bot hali hech qaysi guruhga ulanmagan. Botni Telegram guruhingizga "
                     "qo'shing yoki botga /start bosing. X tekshirilmadi (pul sarflanmadi).")
        else:
            n = check_once(settings, x, tg, state)
            log.info("%s ta yangi post yuborildi." % n if n else "Yangi post yo'q.")
    except HttpError as e:
        if "api.x.com" in e.url:
            log.error(explain_x_error(e))
            code = 1 if e.status in (401, 402, 403) else 0
        else:
            log.error("Telegram xatosi %s: %s", e.status, e.body[:300])
            if e.status == 401:
                log.error("TELEGRAM_BOT_TOKEN noto'g'ri. GitHub Secrets'da tekshiring.")
            else:
                log.error("Bot guruhda turganini tekshiring. Chiqarilgan bo'lsa, qayta qo'shing.")
            code = 1 if e.status in (401, 403) else 0
    except urllib.error.URLError as e:
        log.warning("Internet xatosi: %s. Keyingi safar yana urinadi.", e.reason)
    except Exception as e:  # noqa: BLE001
        log.exception("Kutilmagan xato: %s", e)
        code = 1

    today = date.today()
    try:
        last = date.fromisoformat(state.get("tirik", "2000-01-01"))
    except ValueError:
        last = date(2000, 1, 1)
    if (today - last).days >= KEEPALIVE_DAYS:
        state["tirik"] = today.isoformat()  # omborni "faol" saqlash uchun
    save_state(state)
    return code


def _num(x: float) -> str:
    return str(int(x)) if x == int(x) else str(x)


def setup_logging(to_file: bool = True) -> None:
    fmt = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(fmt)
    root.addHandler(out)
    if to_file:
        f = logging.FileHandler(BASE_DIR / "jurnal.txt", encoding="utf-8")
        f.setFormatter(fmt)
        root.addHandler(f)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows oynasida o'zbekcha harflar uchun
    except Exception:  # noqa: BLE001
        pass
    once = "--bir-marta" in sys.argv
    load_settings_file(BASE_DIR / "sozlamalar.txt")
    setup_logging(to_file=not once)
    settings = Settings()
    problems = settings.problems()
    if problems:
        where = "GitHub Secrets" if once else "sozlamalar.txt"
        log.error("%s to'liq emas:", where)
        for p in problems:
            log.error("  - %s", p)
        log.error("OQING.md dagi yo'riqnomani ko'ring.")
        sys.exit(1)
    if once:
        sys.exit(run_once(settings))
    try:
        run_forever(settings)
    except KeyboardInterrupt:
        log.info("Bot to'xtatildi.")


if __name__ == "__main__":
    main()
