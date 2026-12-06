#!/usr/bin/env python3
"""Channel mover bot: reads posts from a public Telegram channel page (t.me/s/NAME)
and republishes one post every N hours/days to a destination channel.
Admin-only. Never edits or deletes channel posts. Needs: requests, beautifulsoup4.
Env: BOT_TOKEN (required), ADMIN_ID (default 6938948183), DATA_DIR (default .), TG_API (testing only)."""
import os, re, json, time, html, logging, threading, base64, zlib
import requests
from bs4 import BeautifulSoup, NavigableString

TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN = int(os.environ.get("ADMIN_ID", "6938948183"))
DATA = os.environ.get("DATA_DIR", ".")
API = os.environ.get("TG_API", "https://api.telegram.org") + "/bot" + TOKEN
WEB = os.environ.get("WEB_BASE", "https://t.me/s/")
STATE_FILE = os.path.join(DATA, "state.json")
log = logging.getLogger("mover")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
LOCK = threading.Lock()
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

DEFAULT = {"source": None, "dest": None, "dest_title": None, "interval_h": 48.0,
           "order": "oldest", "min_id": 0, "enabled": False, "posted": [], "last_post_ts": 0,
           "awaiting": None, "log": [], "keep_lines": 0, "tail_text": "", "only_photos": False, "cursor": 0,
           "sched": [], "dels": [], "sdest": None, "sdest_title": None, "draft": None}

def load():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    return {**DEFAULT, **s}

def save(s):
    os.makedirs(DATA, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)
    backup(s)

# Free hosts wipe the disk on restart, so settings are also kept in one pinned
# message in the admin's private chat with the bot (edited in place, not a channel post).
def backup(s):
    try:
        keep = {k: v for k, v in s.items() if k not in ("awaiting", "backup_mid", "log", "draft")}
        keep["sched"] = [x for x in keep.get("sched", []) if x["status"] == "pending"]
        def enc(k): return "STATE:" + base64.b64encode(zlib.compress(json.dumps(k).encode())).decode()
        blob = enc(keep)
        if len(blob) > 4000:
            keep["posted"] = keep.get("posted", [])[-150:]
            blob = enc(keep)
        if len(blob) > 4000: return
        mid = s.get("backup_mid")
        if mid:
            try: tg("editMessageText", chat_id=ADMIN, message_id=mid, text=blob); return
            except RuntimeError as e:
                if "not modified" in str(e): return
        r = tg("sendMessage", chat_id=ADMIN, text=blob, disable_notification=True)
        s["backup_mid"] = r["message_id"]
        json.dump(s, open(STATE_FILE, "w"), ensure_ascii=False)
        try: tg("pinChatMessage", chat_id=ADMIN, message_id=r["message_id"], disable_notification=True)
        except Exception: pass
    except Exception as e:
        log.warning("backup failed: %s", e)

def restore():
    if os.path.exists(STATE_FILE): return
    try:
        pm = tg("getChat", chat_id=ADMIN).get("pinned_message") or {}
        t = pm.get("text", "")
        if t.startswith("STATE:"):
            s = {**DEFAULT, **json.loads(zlib.decompress(base64.b64decode(t[6:]))), "backup_mid": pm["message_id"]}
            os.makedirs(DATA, exist_ok=True)
            json.dump(s, open(STATE_FILE, "w"), ensure_ascii=False)
            log.info("state restored from pinned backup")
    except Exception as e:
        log.warning("restore failed: %s", e)

def keepalive():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port = os.environ.get("PORT")
    if not port: return
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        def log_message(self, *a): pass
    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()
    url = os.environ.get("RENDER_EXTERNAL_URL") or (("https://" + os.environ["SPACE_HOST"]) if os.environ.get("SPACE_HOST") else None)
    def ping():
        while url:
            time.sleep(600)
            try: requests.get(url, timeout=20)
            except Exception: pass
    threading.Thread(target=ping, daemon=True).start()

def tg(method, **params):
    r = requests.post(f"{API}/{method}", json=params, timeout=70)
    try:
        j = r.json()
    except Exception:
        raise RuntimeError(f"{method}: HTTP {r.status_code}")
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]

def tg_upload(method, fields, files):
    r = requests.post(f"{API}/{method}", data=fields, files=files, timeout=120)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]

def download(url):
    r = requests.get(url, headers=UA, timeout=60)
    r.raise_for_status()
    return r.content

def say(text, kb=None):
    p = {"chat_id": ADMIN, "text": text, "disable_web_page_preview": True}
    if kb: p["reply_markup"] = {"inline_keyboard": kb}
    try: tg("sendMessage", **p)
    except Exception as e: log.warning("say failed %s", e)

# ---------- reading the public page ----------
def norm_chan(x):
    x = x.strip()
    if re.search(r"t\.me/(\+|joinchat)", x): return None  # private invite links cannot be read
    m = re.search(r"(?:t\.me/(?:s/)?|^@)([A-Za-z0-9_]{4,})", x) or re.fullmatch(r"([A-Za-z0-9_]{4,})", x)
    return m.group(1) if m else None

def to_html(node):
    out = []
    for c in node.children:
        if isinstance(c, NavigableString):
            out.append(html.escape(str(c)))
        elif c.name == "br":
            out.append("\n")
        elif c.name in ("b", "strong", "i", "em", "u", "s", "code", "pre", "tg-spoiler", "tg-emoji", "blockquote"):
            out.append(to_html(c))  # plain text: drop bold/italic/strikethrough/etc, keep the words
        elif c.name == "a":
            href = c.get("href", "")
            if href.startswith("/"): href = "https://t.me" + href
            out.append(f'<a href="{html.escape(href)}">{to_html(c)}</a>' if href.startswith("http") else to_html(c))
        else:
            out.append(to_html(c))
    return "".join(out)

def parse_page(text):
    soup = BeautifulSoup(text, "html.parser")
    posts = []
    for m in soup.select("div.tgme_widget_message[data-post]"):
        try: pid = int(m["data-post"].split("/")[-1])
        except Exception: continue
        t = m.select_one(".tgme_widget_message_text")
        photos = []
        for a in m.select("a.tgme_widget_message_photo_wrap"):
            mm = re.search(r"url\('([^']+)'\)", a.get("style", ""))
            if mm: photos.append(mm.group(1))
        video = None
        v = m.select_one("video")
        if v and v.get("src"): video = v["src"]
        has_other = bool(m.select(".tgme_widget_message_poll, .tgme_widget_message_voice, .tgme_widget_message_document, .tgme_widget_message_sticker, .tgme_widget_message_roundvideo"))
        posts.append({"id": pid, "html": to_html(t).strip() if t else "", "photos": photos,
                      "video": video, "unsupported": has_other and not (t or photos or video)})
    return posts

def fetch_page(chan, before=None, after=None):
    q = f"?before={before}" if before else (f"?after={after}" if after else "")
    url = WEB + chan + q
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    return parse_page(r.text)

def fetch_all(chan, max_pages=80):
    seen, before = {}, None
    for _ in range(max_pages):
        page = fetch_page(chan, before)
        if not page: break
        for p in page: seen[p["id"]] = p
        lo = min(p["id"] for p in page)
        if before is not None and lo >= before: break
        before = lo
        if lo <= 1: break
        time.sleep(0.5)
    return [seen[k] for k in sorted(seen)]

def rewrite(h, keep, tail):
    """Keep the first `keep` lines of the original text (html), then add `tail`. keep=0 means off."""
    if not keep:
        return h
    lines = [l for l in h.split("\n")]
    while lines and not lines[0].strip(): lines.pop(0)
    head = "\n".join(lines[:keep]).strip()
    # close any tag the cut left open
    stack = []
    for m in re.finditer(r"<(/?)([a-z-]+)[^>]*>", head):
        if m.group(1): 
            if stack and stack[-1] == m.group(2): stack.pop()
        else: stack.append(m.group(2))
    head += "".join(f"</{t}>" for t in reversed(stack))
    t = html.escape(tail.strip()) if tail and tail.strip() else ""
    return (head + ("\n\n" + t if t else "")).strip()

# ---------- publishing (only sends new posts, never edits/deletes) ----------
def publish(dest, p, keep=0, tail=""):
    p = dict(p, html=rewrite(p["html"], keep, tail))
    txt, cap_ok = p["html"], len(p["html"]) <= 1000
    plain = lambda v: re.sub(r"<[^>]+>", "", html.unescape(v))
    def send(method, **kw):
        try: return tg(method, chat_id=dest, parse_mode="HTML", **kw)
        except RuntimeError as e:
            if "parse entities" in str(e):
                kw = {k: (plain(v) if k in ("text", "caption") else v) for k, v in kw.items()}
                return tg(method, chat_id=dest, **kw)
            raise
    def send_media(method, field, url, caption):
        # try the link first; if Telegram cannot fetch it, download and upload the file ourselves
        kw = {field: url, **({"caption": caption} if caption else {})}
        try: return send(method, **kw)
        except RuntimeError as e:
            if "parse entities" in str(e) or "HTTP URL" not in str(e) and "wrong" not in str(e).lower(): raise
        data = download(url)
        fields = {"chat_id": dest, "parse_mode": "HTML", **({"caption": caption} if caption else {})}
        try: return tg_upload(method, fields, {field: ("file", data)})
        except RuntimeError as e:
            if "parse entities" not in str(e): raise
            fields["caption"] = plain(caption); fields.pop("parse_mode")
            return tg_upload(method, fields, {field: ("file", data)})
    if p["video"]:
        send_media("sendVideo", "video", p["video"], txt if cap_ok else "")
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif len(p["photos"]) > 1:
        urls = p["photos"][:10]
        media = [{"type": "photo", "media": u} for u in urls]
        if cap_ok and txt: media[0].update(caption=txt, parse_mode="HTML")
        try: tg("sendMediaGroup", chat_id=dest, media=media)
        except RuntimeError:
            files, media = {}, []
            for i, u in enumerate(urls):
                files[f"f{i}"] = ("f%d.jpg" % i, download(u)); media.append({"type": "photo", "media": f"attach://f{i}"})
            if cap_ok and txt: media[0].update(caption=txt, parse_mode="HTML")
            tg_upload("sendMediaGroup", {"chat_id": dest, "media": json.dumps(media)}, files)
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif p["photos"]:
        send_media("sendPhoto", "photo", p["photos"][0], txt if cap_ok else "")
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif txt:
        send("sendMessage", text=txt, disable_web_page_preview=True)
    else:
        return False
    return True

def usable(s, p):
    return (p["id"] >= s["min_id"] and p["id"] not in set(s["posted"]) and (p["html"] or p["photos"] or p["video"])
            and (not s.get("only_photos") or p["photos"]))

def next_post(s):
    """Finds the next post without scanning the whole channel (the page lists 20 posts per request)."""
    chan = s["source"]
    if s["order"] == "oldest":
        cur = max(s.get("cursor", 0), s["min_id"] - 1, 1)
        for _ in range(15):
            page = fetch_page(chan, after=cur)
            if not page: return None
            for p in sorted(page, key=lambda x: x["id"]):
                if usable(s, p): return p
            cur = max(p["id"] for p in page)
            time.sleep(0.3)
        return None
    before = None
    for _ in range(8):
        page = fetch_page(chan, before)
        if not page: return None
        for p in sorted(page, key=lambda x: -x["id"]):
            if usable(s, p): return p
        before = min(p["id"] for p in page)
        time.sleep(0.3)
    return None

POST_LOCK = threading.Lock()

def do_post(manual=False):
    """Runs outside the settings lock so menu buttons stay responsive while it fetches/uploads."""
    if not POST_LOCK.acquire(blocking=False):
        if manual: say("فيه نشر شغال هسه، انتظر ثواني.")
        return
    try:
        with LOCK: s = load()
        if not (s["source"] and s["dest"]):
            say("لازم تحدد القناة القديمة والجديدة أول."); return
        try:
            p = next_post(s)
            if not p:
                say("ما بقى منشورات جديدة بالقناة القديمة. أنتظر لين ينزل منشور جديد.")
                with LOCK: s = load(); s["last_post_ts"] = time.time(); save(s)
                return
            if publish(s["dest"], p, s["keep_lines"], s["tail_text"]):
                with LOCK:
                    s = load()
                    s["posted"].append(p["id"]); s["cursor"] = p["id"]
                    s["log"] = (s["log"] + [f"{time.strftime('%Y-%m-%d %H:%M')} #{p['id']}"])[-20:]
                    s["last_post_ts"] = time.time(); save(s)
                if manual: say(f"اننشر المنشور #{p['id']} بالقناة الجديدة.")
        except Exception as e:
            log.exception("post failed")
            with LOCK:
                s = load(); s["last_post_ts"] = time.time() - s["interval_h"] * 3600 + 1800; save(s)  # retry in 30 min
            say(f"فشل النشر: {e}\nأعيد المحاولة بعد نص ساعة.")
    finally:
        POST_LOCK.release()

# ---------- admin interface ----------
def fmt_int(h):
    return f"{h/24:g} يوم" if h >= 24 else f"{h:g} ساعة"

def status(s):
    nxt = ""
    if s["enabled"] and s["last_post_ts"]:
        left = s["last_post_ts"] + s["interval_h"] * 3600 - time.time()
        nxt = f"\nالمنشور الجاي: بعد {fmt_int(max(left,0)/3600)}" if left > 0 else "\nالمنشور الجاي: بأقرب فرصة"
    return (f"القناة القديمة: {'@'+s['source'] if s['source'] else 'غير محددة'}\n"
            f"القناة الجديدة: {s['dest_title'] or s['dest'] or 'غير محددة'}\n"
            f"المدة بين المنشورات: {fmt_int(s['interval_h'])}\n"
            f"الترتيب: {'من الأقدم' if s['order']=='oldest' else 'من الأحدث'}"
            f"{'، يبدأ من منشور #'+str(s['min_id']) if s['min_id'] else ''}\n"
            f"الأسطر المحفوظة من الأصل: {s['keep_lines'] or 'كلها (بدون تغيير)'}\n"
            f"النص الجديد: {s['tail_text'] or 'لا يوجد'}\n"
            f"صور فقط: {'نعم (المنشورات بدون صورة تنتخطى)' if s['only_photos'] else 'لا'}\n"
            f"الحالة: {'شغال ▶️' if s['enabled'] else 'متوقف ⏸'}\n"
            f"المنشورات اللي اننشرت: {len(s['posted'])}{nxt}\n"
            f"قناة المجدولة: {s['sdest_title'] or s['sdest'] or 'غير محددة'}، بالانتظار: {sum(1 for x in s['sched'] if x['status'] == 'pending')}")

MENU = [[{"text": "📥 القناة القديمة", "callback_data": "set_source"}, {"text": "📤 القناة الجديدة", "callback_data": "set_dest"}],
        [{"text": "⏱ المدة", "callback_data": "set_interval"}, {"text": "↕️ الترتيب", "callback_data": "toggle_order"}],
        [{"text": "▶️ تشغيل / ⏸ إيقاف", "callback_data": "toggle"}, {"text": "🚀 انشر الآن", "callback_data": "now"}],
        [{"text": "✂️ عدد الأسطر المحفوظة", "callback_data": "set_keep"}, {"text": "📝 النص الجديد", "callback_data": "set_tail"}],
        [{"text": "🖼 صور فقط: تشغيل/إيقاف", "callback_data": "toggle_photos"}],
        [{"text": "🗓 منشور مجدول جديد", "callback_data": "sp_new"}, {"text": "📋 المنشورات المجدولة", "callback_data": "sp_list"}],
        [{"text": "📣 قناة المنشورات المجدولة", "callback_data": "set_sdest"}],
        [{"text": "🔢 ابدأ من منشور رقم", "callback_data": "set_from"}, {"text": "🔄 تصفير", "callback_data": "reset"}]]

def show_menu(s): say("إعدادات بوت نقل المنشورات\n\n" + status(s), MENU)

PROMPTS = {"sdest": "ارسل معرف القناة اللي تنشر فيها المنشورات المجدولة (@name)، أو حوّل لي أي منشور منها. لازم البوت أدمن فيها بصلاحية النشر والحذف.",
           "source": "ارسل معرف القناة القديمة (@name أو رابط t.me/name). لازم تكون عامة.",
           "dest": "ارسل معرف القناة الجديدة (@name)، أو حوّل لي أي منشور منها. لازم البوت يكون أدمن فيها بصلاحية النشر.",
           "interval": "ارسل المدة بين كل منشور: مثلاً 2d (يومين) أو 3d أو 12h. الحد الأدنى ساعة.",
           "keep": "كم سطر من أول كل منشور يبقى نفسه؟ ارسل رقم (مثلاً 2 أو 3). 0 = لا أغيّر الوصف أبداً.",
           "tail": "ارسل النص الجديد اللي ينحط بدل باقي الوصف (يتكرر بكل منشور). ارسل - (شرطة) لحذف النص بدون استبدال.",
           "from": "ارسل رقم المنشور اللي يبدأ منه (الرقم اللي بآخر رابط المنشور، مثلاً t.me/name/57 يعني 57). 0 = من البداية."}

def set_source(s, text):
    c = norm_chan(text)
    if not c: return "ما فهمت المعرف. مثال: @mychannel"
    try: page = fetch_page(c)
    except Exception as e: return f"ما قدرت أفتح صفحة القناة: {e}"
    if not page: return "القناة مو عامة أو ما اكو منشورات تظهر بصفحتها (t.me/s/" + c + ")."
    s.update(source=c, posted=[], min_id=0, cursor=0); save(s)
    return f"تمام. القناة القديمة @{c}، قريت آخر {len(page)} منشور من صفحتها."

def set_dest(s, msg, key="dest"):
    chat = None
    fo = msg.get("forward_origin") or {}
    if fo.get("type") == "channel": ref = fo["chat"]["id"]
    else:
        t = (msg.get("text") or "").strip()
        c = norm_chan(t) if not re.fullmatch(r"-100\d+", t) else None
        ref = ("@" + c) if c else (int(t) if re.fullmatch(r"-100\d+", t) else None)
    if ref is None: return "ما فهمت المعرف. مثال: @newchannel"
    try:
        chat = tg("getChat", chat_id=ref)
        me = tg("getMe")
        mem = tg("getChatMember", chat_id=chat["id"], user_id=me["id"])
    except Exception as e:
        return f"ما قدرت أوصل للقناة: {e}\nتأكد البوت مضاف أدمن فيها."
    if chat.get("type") != "channel": return "هاي مو قناة."
    if mem.get("status") != "administrator" or not mem.get("can_post_messages"):
        return "البوت مو أدمن بصلاحية نشر الرسائل بهالقناة. ضيفه أدمن وفعّل (Post messages) وارسل مرة ثانية."
    s[key] = chat["id"]; s[key + "_title"] = chat.get("title") or str(chat["id"]); save(s)
    return f"تمام. القناة: {s[key + '_title']}"

def parse_interval(t):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([dhDH]?)\s*", t)
    if not m: return None
    v = float(m.group(1)) * (24 if m.group(2).lower() != "h" else 1)
    return v if v >= 1 else None

def handle_text(s, msg):
    text = (msg.get("text") or "").strip()
    aw = s.get("awaiting")
    if text.startswith("/"):
        s["awaiting"] = None
        cmd, _, arg = text.partition(" "); cmd = cmd.split("@")[0].lower(); arg = arg.strip()
        if cmd in ("/start", "/menu", "/settings"): return show_menu(s)
        if cmd == "/status": return say(status(s), MENU)
        if cmd in ("/schedule", "/new"): return sp_start(s)
        if cmd == "/list": return sp_list(s)
        if cmd == "/cancel" and arg: return sp_cancel(s, arg)
        if cmd == "/source" and arg: say(set_source(s, arg)); return
        if cmd == "/dest" and arg: say(set_dest(s, {"text": arg})); return
        if cmd == "/interval" and arg:
            h = parse_interval(arg)
            if h is None: return say("مثال: /interval 2d أو /interval 12h")
            s["interval_h"] = h; save(s); return say(f"المدة صارت {fmt_int(h)}.")
        return show_menu(s)
    if aw and aw.startswith("sp_"): return sp_step(s, msg)
    if aw == "sdest": r = set_dest(s, msg, "sdest")
    elif aw == "source": r = set_source(s, text)
    elif aw == "dest": r = set_dest(s, msg)
    elif aw == "interval":
        h = parse_interval(text)
        if h is None: return say("ما فهمت. اكتب مثلاً 2d أو 12h")
        s["interval_h"] = h; save(s); r = f"المدة صارت {fmt_int(h)}."
    elif aw == "keep":
        if not text.isdigit() or int(text) > 20: return say("ارسل رقم من 0 إلى 20.")
        s["keep_lines"] = int(text); save(s); r = f"يبقى أول {text} سطر من الأصل." if int(text) else "ما راح أغيّر الوصف."
    elif aw == "tail":
        s["tail_text"] = "" if text == "-" else (msg.get("text") or "").strip(); save(s); r = "حفظت النص الجديد." if s["tail_text"] else "حذفت النص الجديد."
    elif aw == "from":
        if not text.isdigit(): return say("ارسل رقم فقط.")
        s["min_id"] = int(text); s["cursor"] = 0; save(s); r = f"يبدأ من منشور #{text}."
    else: return show_menu(s)
    s["awaiting"] = None; save(s); say(r); show_menu(s)

def handle_cb(s, cb):
    d = cb["data"]
    try: tg("answerCallbackQuery", callback_query_id=cb["id"])
    except Exception: pass
    if d in ("set_sdest", "set_source", "set_dest", "set_interval", "set_from", "set_keep", "set_tail"):
        s["awaiting"] = d[4:]; save(s); return say(PROMPTS[d[4:]])
    if d == "sp_new": return sp_start(s)
    if d == "sp_list": return sp_list(s)
    if d == "sp_ok": return sp_confirm(s)
    if d.startswith("sp_dnow:"): return sp_dnow(s, d.split(":", 1)[1])
    if d == "sp_no":
        s["draft"] = None; s["awaiting"] = None; save(s); return say("لغيت.")
    if d.startswith("sp_cancel:"): return sp_cancel(s, d.split(":", 1)[1])
    if d == "toggle_order":
        s["order"] = "newest" if s["order"] == "oldest" else "oldest"; save(s); return show_menu(s)
    if d == "toggle_photos":
        s["only_photos"] = not s["only_photos"]; save(s); return show_menu(s)
    if d == "toggle":
        if not s["enabled"] and not (s["source"] and s["dest"]): return say("حدد القناتين أول.")
        s["enabled"] = not s["enabled"]
        if s["enabled"]: s["last_post_ts"] = 0
        save(s); return show_menu(s)
    if d == "now":
        threading.Thread(target=do_post, kwargs={"manual": True}, daemon=True).start(); return say("أحاول أنشر التالي...")
    if d == "reset":
        s["posted"] = []; s["cursor"] = 0; s["last_post_ts"] = 0; save(s); return say("صفّرت السجل. يبدأ من جديد.")

# ---------- scheduled posts (written by the admin, optional auto-delete, optional repeat) ----------
TZ_OFF = 3 * 3600  # Baghdad, UTC+3, no DST

def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts + TZ_OFF))

def calendar_ts(y, mo, d, h, mi):
    import calendar
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h < 24 and mi < 60): raise ValueError
    return calendar.timegm((y, mo, d, h, mi, 0)) - TZ_OFF

UNIT = {"m": 60, "h": 3600, "d": 86400}
UNIT_AR = {"د": 60, "دقيقة": 60, "دقايق": 60, "ساعة": 3600, "ساعات": 3600, "يوم": 86400, "ايام": 86400, "أيام": 86400}

def parse_span(t):
    """'5h', '30m', '2d', '5 ساعات' -> seconds, else None"""
    t = t.strip().lower().replace("بعد", "").strip()
    m = re.fullmatch(r"\+?\s*(\d+(?:\.\d+)?)\s*([mhd])", t)
    if m: return float(m.group(1)) * UNIT[m.group(2)]
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(\S+)", t)
    if m and m.group(2) in UNIT_AR: return float(m.group(1)) * UNIT_AR[m.group(2)]
    return None

def parse_clock(t):
    m = re.fullmatch(r"(?:at|@|الساعة)?\s*(\d{1,2}):(\d{2})", t.strip().lower())
    if not m: return None
    h, mi = int(m.group(1)), int(m.group(2))
    return (h, mi) if h < 24 and mi < 60 else None

def next_clock(h, mi, after):
    loc = time.gmtime(after + TZ_OFF)
    ts = calendar_ts(loc.tm_year, loc.tm_mon, loc.tm_mday, h, mi)
    while ts <= after: ts += 86400
    return ts

def parse_when(t, now=None):
    now = now or time.time()
    t = t.strip().lower()
    if t in ("now", "الان", "الآن"): return now
    sp = parse_span(t)
    if sp: return now + sp
    ck = parse_clock(t)
    if ck: return next_clock(ck[0], ck[1], now)
    loc = time.gmtime(now + TZ_OFF)
    m = re.fullmatch(r"(?:(\d{4})-)?(\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})", t)
    if m:
        y = int(m.group(1) or loc.tm_year); a, b = int(m.group(2)), int(m.group(3))
        mo, d = (a, b) if m.group(1) else (b, a)  # without a year: DD/MM
        try: return calendar_ts(y, mo, d, int(m.group(4)), int(m.group(5)))
        except Exception: return None
    return None

def parse_repeat(t):
    t = t.strip().lower()
    if t in ("0", "-", "no", "لا", "none", "مرة", "مرة وحدة"): return 0
    if t in ("daily", "يوميا", "يوميًا", "كل يوم", "يومي"): return 86400
    if t in ("weekly", "اسبوعي", "أسبوعي", "كل اسبوع", "كل أسبوع"): return 7 * 86400
    m = re.fullmatch(r"(?:every|كل)\s*(.+)", t)
    sp = parse_span(m.group(1)) if m else None
    return sp if sp and sp >= 3600 else None

def fmt_dur(sec):
    return f"{sec/86400:g} يوم" if sec >= 86400 else (f"{sec/3600:g} ساعة" if sec >= 3600 else f"{sec/60:g} دقيقة")

def fmt_del(x):
    if x["del_mode"] == "after": return "بعد " + fmt_dur(x["del_val"])
    if x["del_mode"] == "at": return f"الساعة {x['del_val'] // 60:02d}:{x['del_val'] % 60:02d} (أقرب مرة بعد النشر)"
    return "بدون حذف"

def fmt_rep(x):
    r = x.get("repeat_s") or 0
    return "مرة وحدة" if not r else ("يومياً بنفس الوقت" if r == 86400 else "كل " + fmt_dur(r))

def reply_id(t):
    m = re.search(r"(\d+)\s*/?\s*(?:\?.*)?$", t.strip())
    return int(m.group(1)) if m else None

def sp_start(s):
    if not s.get("sdest"):
        s["awaiting"] = "sp_after_dest"; save(s); return say(PROMPTS["sdest"])
    s["awaiting"] = "sp_reply"; s["draft"] = {}; save(s)
    say("منشور مجدول جديد.\nهل هو رد على منشور بالقناة؟ ارسل رابط المنشور أو رقمه، أو 0 إذا منشور عادي.\nالقناة: " + (s["sdest_title"] or str(s["sdest"])))

def sp_step(s, msg):
    aw = s["awaiting"]
    text = (msg.get("text") or "").strip()
    dr = s.setdefault("draft", {}) or {}
    s["draft"] = dr
    if aw == "sp_after_dest":
        r = set_dest(s, msg, "sdest"); say(r)
        if s.get("sdest") and "تمام" in r: return sp_start(s)
        return
    if aw == "sp_reply":
        if text in ("0", "-", "لا"): dr["reply"] = None
        else:
            n = reply_id(text)
            if not n: return say("ما فهمت. ارسل رابط المنشور (t.me/.../57) أو رقمه، أو 0.")
            dr["reply"] = n
        s["awaiting"] = "sp_content"; save(s)
        return say("ارسل المنشور: نص، أو صورة مع نص، أو بصمة صوتية (أو فيديو). راح انشره بنفس شكله.")
    if aw == "sp_content":
        if not any(msg.get(k) for k in ("text", "photo", "voice", "video", "audio", "animation", "document", "video_note")):
            return say("ارسل نص أو صورة أو بصمة صوتية.")
        if msg.get("media_group_id"): return say("ارسل منشور واحد كل مرة (صورة وحدة).")
        dr["mid"] = msg["message_id"]; s["awaiting"] = "sp_time"; save(s)
        return say("متى أنشره؟ بتوقيت بغداد.\nأمثلة: now، بعد 5h، +30m، 18:30، 25/12 09:00")
    if aw == "sp_time":
        ts = parse_when(text)
        if ts is None: return say("ما فهمت الوقت. أمثلة: now، 5h، 18:30، 25/12 09:00")
        dr["ts"] = ts; s["awaiting"] = "sp_rep"; save(s)
        return say("هل يتكرر؟ اكتب: يومي (نفس الوقت كل يوم)، أو أسبوعي، أو كل 12h، أو 0 مرة وحدة.")
    if aw == "sp_rep":
        r = parse_repeat(text)
        if r is None: return say("ما فهمت. اكتب: يومي، أسبوعي، كل 12h، أو 0.")
        dr["repeat_s"] = r; s["awaiting"] = "sp_del"; save(s)
        return say("متى أحذفه؟\n• بعد مدة من النشر: مثلاً 10h أو 3d\n• بنفس الوقت كل يوم: at 23:00 (يحذفه بأقرب 23:00 بعد النشر)\n• 0 بدون حذف")
    if aw == "sp_del":
        if text in ("0", "-", "no", "لا"): dr.update(del_mode="none", del_val=0)
        elif parse_clock(text) and text.strip().lower().startswith(("at", "@", "الساعة")):
            h, mi = parse_clock(text); dr.update(del_mode="at", del_val=h * 60 + mi)
        else:
            sp = parse_span(text)
            if not sp or sp < 60: return say("ما فهمت. أمثلة: 10h، 3d، at 23:00، أو 0.")
            if dr.get("repeat_s") and sp >= dr["repeat_s"]: return say("الحذف لازم يكون قبل النشر التالي. اختار مدة أقصر.")
            dr.update(del_mode="after", del_val=sp)
        s["awaiting"] = "sp_confirm"; save(s)
        x = {**dr}
        say(f"تأكيد:\nينشر: {fmt_ts(dr['ts'])} (بغداد)\nالتكرار: {fmt_rep(x)}\nالحذف: {fmt_del(x)}\n"
            + (f"رد على منشور رقم {dr['reply']}\n" if dr.get("reply") else "") + f"القناة: {s['sdest_title'] or s['sdest']}",
            [[{"text": "✅ جدولة", "callback_data": "sp_ok"}, {"text": "❌ إلغاء", "callback_data": "sp_no"}]])
        return
    if aw == "sp_confirm": return say("اضغط ✅ أو ❌ بالرسالة اللي فوق.")

def sp_confirm(s):
    dr = s.get("draft")
    if not dr or "del_mode" not in dr: return say("ما اكو منشور بالانتظار. اضغط 🗓 من القائمة.")
    n = max([x["id"] for x in s["sched"]] + [0]) + 1
    s["sched"].append({"id": n, "dest": s["sdest"], "src_mid": dr["mid"], "reply": dr.get("reply"), "publish_ts": dr["ts"],
                       "repeat_s": dr.get("repeat_s", 0), "del_mode": dr["del_mode"], "del_val": dr["del_val"], "status": "pending", "fails": 0})
    s["draft"] = None; s["awaiting"] = None; save(s)
    say(f"انجدول المنشور #{n} ✅\nينشر {fmt_ts(dr['ts'])} (بغداد)، {fmt_rep(dr)}، الحذف: {fmt_del(dr)}.\nلا تحذف رسالتك الأصلية من هذي المحادثة (البوت ينسخها منها كل مرة).")

def sp_list(s):
    items = [x for x in s["sched"] if x["status"] == "pending"]
    dels = s.get("dels", [])
    if not items and not dels: return say("ما اكو منشورات مجدولة.")
    for x in items:
        say(f"#{x['id']} | ينشر {fmt_ts(x['publish_ts'])} | {fmt_rep(x)} | الحذف: {fmt_del(x)}",
            [[{"text": "🗑 إلغاء الجدولة", "callback_data": f"sp_cancel:{x['id']}"}]])
    for d in dels:
        say(f"منشور #{d['item']} (رسالة {d['msg_id']}) يحذف {fmt_ts(d['ts'])}", [[{"text": "🗑 احذف الآن", "callback_data": f"sp_dnow:{d['msg_id']}"}]])

def sp_cancel(s, ident):
    try: n = int(str(ident).lstrip("#"))
    except ValueError: return say("اكتب رقم المنشور، مثلاً /cancel 3")
    for x in s["sched"]:
        if x["id"] == n and x["status"] == "pending":
            x["status"] = "done"; save(s); return say(f"لغيت الجدولة #{n}. (الرسائل اللي انشرت ويا حذفها المجدول تبقى حتى وقتها.)")
    say("ما لقيت هالرقم.")

def sp_dnow(s, mid):
    for d in list(s.get("dels", [])):
        if str(d["msg_id"]) == str(mid):
            try: tg("deleteMessage", chat_id=d["dest"], message_id=d["msg_id"])
            except Exception as e: return say(f"ما قدرت أحذفه: {e}")
            s["dels"].remove(d); save(s); return say("انحذف 🗑")
    say("ما لقيته.")

def sp_tick():
    now = time.time()
    with LOCK: s = load()
    changed = False
    for x in s["sched"]:
        if x["status"] != "pending" or x["publish_ts"] > now: continue
        try:
            p = {"chat_id": x["dest"], "from_chat_id": ADMIN, "message_id": x["src_mid"]}
            if x.get("reply"): p["reply_parameters"] = {"message_id": x["reply"], "allow_sending_without_reply": True}
            r = tg("copyMessage", **p)
            when = x["publish_ts"]
            if x["del_mode"] == "after": dts = now + x["del_val"]
            elif x["del_mode"] == "at": dts = next_clock(x["del_val"] // 60, x["del_val"] % 60, now)
            else: dts = None
            if dts: s.setdefault("dels", []).append({"item": x["id"], "dest": x["dest"], "msg_id": r["message_id"], "ts": dts})
            rep = x.get("repeat_s") or 0
            if rep:
                nxt = when + rep
                while nxt <= now: nxt += rep
                x["publish_ts"] = nxt
            else: x["status"] = "done"
            x["fails"] = 0; changed = True
            say(f"اننشر المنشور #{x['id']} ✅" + (f"، يحذف {fmt_ts(dts)}" if dts else "") + (f"، الجاي {fmt_ts(x['publish_ts'])}" if rep else ""))
        except Exception as e:
            x["fails"] = x.get("fails", 0) + 1; changed = True
            if x["fails"] >= 3:
                x["status"] = "done"; say(f"فشل المنشور المجدول #{x['id']}: {e}\nألغيته بعد 3 محاولات.")
    for d in list(s.get("dels", [])):
        if d["ts"] > now: continue
        try: tg("deleteMessage", chat_id=d["dest"], message_id=d["msg_id"])
        except Exception as e:
            if "not found" not in str(e).lower() and d.get("fails", 0) < 3:
                d["fails"] = d.get("fails", 0) + 1; changed = True; continue
        s["dels"].remove(d); changed = True
        say(f"انحذف المنشور #{d['item']} 🗑")
    if changed:
        with LOCK:
            cur = load()
            mine = {x["id"]: x for x in s["sched"]}
            cur["sched"] = [x if x["status"] == "done" else mine.get(x["id"], x) for x in cur["sched"]]
            cur["dels"] = s.get("dels", [])
            save(cur)

def scheduler():
    while True:
        time.sleep(30)
        try: sp_tick()
        except Exception: log.exception("sp_tick")
        try:
            with LOCK: s = load()
            if s["enabled"] and s["source"] and s["dest"] and time.time() - s["last_post_ts"] >= s["interval_h"] * 3600:
                do_post()
        except Exception: log.exception("scheduler")

def main():
    keepalive()
    if not TOKEN:
        log.error("BOT_TOKEN not set; waiting")
        while True: time.sleep(60)
    try: log.info("bot started as @%s", tg("getMe").get("username"))
    except Exception as e: log.error("getMe failed (bad token?): %s", e)
    restore()
    threading.Thread(target=scheduler, daemon=True).start()
    offset = None
    while True:
        try:
            ups = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query"])
        except Exception as e:
            log.warning("poll: %s", e); time.sleep(5); continue
        for u in ups:
            offset = u["update_id"] + 1
            msg = u.get("message"); cb = u.get("callback_query")
            uid = (msg or cb or {}).get("from", {}).get("id")
            if uid != ADMIN: continue  # ignore everyone else
            with LOCK:
                s = load()
                try:
                    if msg and msg.get("chat", {}).get("type") == "private": handle_text(s, msg)
                    elif cb: handle_cb(s, cb)
                except Exception: log.exception("handler")

if __name__ == "__main__":
    main()
