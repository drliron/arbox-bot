#!/usr/bin/env python3
"""Arbox auto-booking bot (member account). Standard library only.

Usage:
  python arbox_bot.py check      # log in, show what it would do, never books
  python arbox_bot.py telegram   # only read/answer Telegram messages, never books
  python arbox_bot.py run        # Telegram + book classes whose window is (about to be) open

Secrets (environment variables):
  ARBOX_TOKEN                          your Arbox login token (or ARBOX_EMAIL + ARBOX_PASSWORD)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID optional: control and notifications via Telegram
Wanted classes live in bookings.json (the Telegram commands edit that file).

API reference: unofficial, reverse-engineered (apiappv2.arboxapp.com).
"""
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

BASE = os.environ.get("ARBOX_BASE", "https://apiappv2.arboxapp.com")
TG_BASE = os.environ.get("TELEGRAM_BASE", "https://api.telegram.org")
UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
BURST_SECONDS = 45          # how long to keep trying once the window opens
STRIKE_OFFSET = 0.25        # fire this many seconds before the window opens
CATCHUP = int(os.environ.get("ARBOX_CATCHUP", "2400"))   # still book if the window opened up to this many seconds ago
WAIT_MAX = int(os.environ.get("ARBOX_WAIT_MAX", "960"))  # max seconds a run will sleep for a window
HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "bookings.json")


def log(*a):
    print(*a, flush=True)


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {str(body)[:200]}")
        self.status = status
        self.body = body


# ---------------------------------------------------------------- Arbox API

def call(method, path, token=None, body=None, extra=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "version": "11",
        "referername": "app",
        "User-Agent": UA,
    }
    if token:
        headers["accesstoken"] = token
    headers.update(extra or {})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw, status = r.read().decode(errors="replace"), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode(errors="replace"), e.code
    try:
        js = json.loads(raw) if raw else {}
    except ValueError:
        js = {"raw": raw[:300]}
    failed = status >= 400 or (isinstance(js, dict) and js.get("error"))
    if failed:
        if "Just a moment" in raw or "cf-" in raw[:500].lower():
            log("!! Looks like a Cloudflare bot challenge (the host IP is being blocked).")
        raise ApiError(status, js)
    return js


def login():
    # Preferred: a ready-made token (ARBOX_TOKEN), so no password is stored anywhere.
    tok = os.environ.get("ARBOX_TOKEN", "").strip()
    if tok:
        return tok
    email, pw = os.environ.get("ARBOX_EMAIL"), os.environ.get("ARBOX_PASSWORD")
    if not (email and pw):
        raise SystemExit("Set ARBOX_TOKEN (or ARBOX_EMAIL and ARBOX_PASSWORD) as GitHub repo secrets.")
    js = call("POST", "/api/v2/user/login", body={"email": email, "password": pw})
    return js["data"]["token"]


def discover(token, gym):
    boxes = call("GET", "/api/v2/boxes", token)["data"]
    cands = [b for b in boxes if b.get("active") == 1] or boxes
    if gym:
        cands = [b for b in cands if gym.lower() in ((b.get("box") or {}).get("name", "")).lower()]
    if not cands:
        raise SystemExit("No gym matched. Check 'gym' in bookings.json.")
    if len(cands) > 1:
        names = ", ".join((b.get("box") or {}).get("name", "?") for b in cands)
        raise SystemExit(f"Several gyms found ({names}). Set 'gym' in bookings.json.")
    b = cands[0]
    ctx = {
        "box_id": b["box_fk"],
        "loc_id": b["locations_box_fk"],
        "hdr": {"whiteLabel": str((b.get("box") or {}).get("external_url_id") or ""),
                "boxFk": str(b["box_fk"]), "lang": "en"},
    }
    log("gym:", (b.get("box") or {}).get("name"))
    return ctx


def find_membership(token, ctx, verbose=False):
    """Best effort: the exact response shape is not documented, so be tolerant."""
    try:
        js = call("GET", f"/api/v2/boxes/{ctx['box_id']}/memberships/1", token, extra=ctx["hdr"])
    except ApiError as e:
        log("membership lookup failed:", e)
        return None
    data = js.get("data")
    if isinstance(data, dict):
        data = data.get("memberships") or data.get("data") or [data]
    items = [m for m in (data or []) if isinstance(m, dict) and m.get("id")]
    today = datetime.now().date().isoformat()

    def rank(m):  # best first: active, not ended, not out of sessions, latest start
        end = str(m.get("end") or "9999-12-31")[:10]
        return (not m.get("active", 1), end < today, m.get("sessions_left") == 0,
                [-ord(c) for c in str(m.get("start") or "")[:10]])
    items.sort(key=rank)
    if items:
        m = items[0]
        log(f"{len(items)} membership(s); using one with active={m.get('active')}, "
            f"start={str(m.get('start'))[:10]}, end={str(m.get('end'))[:10]}, sessions_left={m.get('sessions_left')}")
    return items[0]["id"] if items else None


def fetch_schedule(token, ctx, d_from, d_to):
    body = {"from": f"{d_from}T00:00:00.000Z", "to": f"{d_to}T00:00:00.000Z",
            "locations_box_id": ctx["loc_id"], "boxes_id": ctx["box_id"]}
    return call("POST", "/api/v2/schedule/betweenDates", token, body, ctx["hdr"]).get("data") or []


# ---------------------------------------------------------------- Telegram

def tg(method, **params):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{TG_BASE}/bot{tok}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def notify(text):
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (os.environ.get("TELEGRAM_BOT_TOKEN") and chat):
        return
    try:
        tg("sendMessage", chat_id=chat, text=text)
    except Exception as e:  # notifications are best effort
        log("telegram failed:", type(e).__name__)


HELP = (
    "Commands:\n"
    "book thursday 07:00\n"
    "book 2026-12-03 18:00\n"
    "book 3/12 18:00 wod   (optional class name at the end)\n"
    "book every sunday 18:00   (repeats weekly)\n"
    "cancel thursday 07:00  /  cancel every sunday 18:00\n"
    "list\n"
    "I book when registration opens (48h before) and tell you the result."
)


HE_DAYS = {"ראשון": 6, "שני": 0, "שלישי": 1, "רביעי": 2, "חמישי": 3, "שישי": 4, "שבת": 5}


def fuzzy(word, options, cutoff=0.7):
    m = difflib.get_close_matches(word, options, n=1, cutoff=cutoff)
    return m[0] if m else None


def parse_time(s):
    """'07:00', '7', '7.30', '7pm' -> (hour, minute) or None."""
    m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", s.lower())
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return (h, mi) if h <= 23 and mi <= 59 else None


def next_date(wd, hh, mm, now, tz):
    for i in range(8):
        d = (now + timedelta(days=i)).date()
        if d.weekday() == wd and datetime.combine(d, dtime(hh, mm), tz) > now:
            return d
    raise ValueError("no such day")


def parse_request(text, now, tz):
    """Returns ('list'|'help',) or (cmd, entry) with cmd in book/cancel. Raises ValueError with a friendly message."""
    parts = text.strip().split()
    if not parts:
        return None
    cmd, rest = parts[0].lower().lstrip("/").split("@")[0], parts[1:]
    cmd = fuzzy(cmd, ["book", "cancel", "list", "help", "start"]) or cmd  # forgives typos like "cancle"
    if cmd in ("list", "help", "start"):
        return ("help",) if cmd in ("help", "start") else ("list",)
    if cmd not in ("book", "cancel"):
        return None
    rest = [w for w in rest if w.lower() not in ("on", "at", "יום")]
    weekly = bool(rest) and (rest[0].lower() in ("weekly",) or fuzzy(rest[0].lower(), ["every"], 0.75) == "every")
    if weekly:
        rest = rest[1:]
    if len(rest) >= 2 and parse_time(rest[0]) and not parse_time(rest[1]):
        rest[0], rest[1] = rest[1], rest[0]  # "07:00 thursday" works too
    if len(rest) < 2:
        raise ValueError("I need a day and a time, e.g. book thursday 07:00")
    day, t, name = rest[0].lower(), rest[1], " ".join(rest[2:])
    parsed = parse_time(t)
    if not parsed:
        raise ValueError("The time must look like 07:00")
    hh, mm = parsed
    t = f"{hh:02d}:{mm:02d}"
    if day in ("tmrw", "tmr", "tom"):
        day = "tomorrow"
    wd = HE_DAYS.get(day)
    if wd is None:
        wd = next((i for i, w in enumerate(WEEKDAYS) if len(day) >= 3 and w.startswith(day)), None)
    if wd is None and not re.fullmatch(r"[\d/\-]+", day):
        f = fuzzy(day, WEEKDAYS + ["today", "tomorrow"], 0.75)
        if f in WEEKDAYS:
            wd = WEEKDAYS.index(f)
        elif f:
            day = f
    entry = {"time": t}
    if name:
        entry["name"] = name
    if weekly:
        if wd is None:
            raise ValueError("After 'every' I need a weekday, e.g. every sunday 18:00")
        entry["weekday"] = WEEKDAYS[wd]
    elif wd is not None:
        entry["date"] = next_date(wd, hh, mm, now, tz).isoformat()
    elif day == "today":
        entry["date"] = now.date().isoformat()
    elif day == "tomorrow":
        entry["date"] = (now + timedelta(days=1)).date().isoformat()
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        entry["date"] = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    elif re.fullmatch(r"\d{1,2}/\d{1,2}", day):
        d, mo = (int(x) for x in day.split("/"))
        y = now.year
        if datetime(y, mo, d).date() < now.date():
            y += 1
        entry["date"] = datetime(y, mo, d).date().isoformat()
    else:
        raise ValueError("I did not understand the day. Use a weekday, tomorrow, 2026-12-03 or 3/12")
    return (cmd, entry)


def same(a, b):
    return a.get("time") == b.get("time") and a.get("date") == b.get("date") and a.get("weekday") == b.get("weekday")


def describe(e):
    when = f"every {e['weekday']}" if "weekday" in e else e["date"]
    return f"{when} {e['time']}" + (f" ({e['name']})" if e.get("name") else "")


def handle_message(text, cfg, now, tz, open_h):
    try:
        req = parse_request(text, now, tz)
    except ValueError as e:
        return f"❌ {e}\n\n{HELP}"
    if req is None:
        return HELP
    classes = cfg.setdefault("classes", [])
    if req[0] == "help":
        return HELP
    if req[0] == "list":
        return "📋 " + ("\n".join(describe(e) for e in classes) if classes else "Nothing scheduled.")
    cmd, entry = req
    if cmd == "cancel":
        keep = [e for e in classes if not same(e, entry)]
        removed = len(classes) - len(keep)
        cfg["classes"] = keep
        return f"🗑 Removed {describe(entry)}" if removed else f"I did not find {describe(entry)} in the list."
    if any(same(e, entry) for e in classes):
        return f"Already on the list: {describe(entry)}"
    reply = f"✅ Added: {describe(entry)}"
    if "date" in entry:
        start = datetime.strptime(f"{entry['date']} {entry['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        if start <= now:
            return "❌ That class has already started."
        open_at = start - timedelta(hours=open_h)
        if open_at < now - timedelta(seconds=CATCHUP):
            entry["force"] = True
            reply += "\nRegistration is already open, so I will try to book it right away."
        else:
            reply += f"\nRegistration opens {open_at.strftime('%a %d/%m %H:%M')}; I will book it then."
    classes.append(entry)
    return reply


def poll_telegram(cfg, now, tz, open_h):
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (os.environ.get("TELEGRAM_BOT_TOKEN") and chat):
        return
    try:
        updates = tg("getUpdates", timeout=0).get("result", [])
    except Exception as e:
        log("telegram poll failed:", type(e).__name__)
        return
    for u in updates:
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(chat):
            continue  # ignore everyone except you
        if msg.get("text"):
            notify(handle_message(msg["text"], cfg, now, tz, open_h))
    if updates:  # confirm, so these messages are not delivered again
        try:
            tg("getUpdates", offset=max(u["update_id"] for u in updates) + 1, timeout=0)
        except Exception as e:
            log("telegram confirm failed:", type(e).__name__)
    log(f"telegram: {len(updates)} new message(s)")


# ---------------------------------------------------------------- targets

def expand_targets(cfg, now, horizon_days):
    out = {}
    for c in cfg.get("classes", []):
        t, name, force = c["time"], c.get("name", ""), bool(c.get("force"))
        if "date" in c:
            out[(c["date"], t, name)] = {"date": c["date"], "time": t, "name": name, "force": force, "entry": c}
        elif "weekday" in c:
            wd = WEEKDAYS.index(c["weekday"].lower())
            for i in range(horizon_days + 1):
                d = (now + timedelta(days=i)).date()
                if d.weekday() == wd and (d.isoformat(), t, name) not in out:  # a one-off request wins
                    out[(d.isoformat(), t, name)] = {"date": d.isoformat(), "time": t, "name": name,
                                                      "force": False, "entry": c}
    return [out[k] for k in sorted(out)]


def match(items, date, t, name):
    for it in items:
        label = ((it.get("box_categories") or {}).get("name", "") + " " +
                 ((it.get("series") or {}).get("series_name", ""))).lower()
        if it.get("date") == date and str(it.get("time", ""))[:5] == t and it.get("status", "active") == "active":
            if not name or name.lower() in label:
                return it
    return None


# ---------------------------------------------------------------- booking

def strike(token, ctx, mid, item, date):
    """Try to book `item`; returns 'BOOKED', 'WAITLIST' or 'FAILED'."""
    body = {"schedule_id": item["id"], "membership_user_id": mid}
    deadline = time.time() + BURST_SECONDS
    attempt, relogged, standby_tried = 0, False, False
    while time.time() < deadline:
        attempt += 1
        try:
            call("POST", "/api/v2/scheduleUser/insert", token, body, ctx["hdr"])
            log(f"booked on attempt {attempt}")
            return "BOOKED"
        except ApiError as e:
            msg = json.dumps(e.body, ensure_ascii=False)
            if e.status == 425 or "alreadyRegistered" in msg:
                return "BOOKED"
            if e.status == 401:
                notify("Arbox bot: login token rejected (401). Generate a new token.")
                if os.environ.get("ARBOX_TOKEN") or relogged:
                    return "FAILED"
                token, relogged = login(), True
                continue
            log(f"attempt {attempt}: {e.status} {msg[:120]}")
        if attempt % 3 == 0:  # look at the class again: booked? full?
            nxt = (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=1)).date().isoformat()
            fresh = next((x for x in fetch_schedule(token, ctx, date, nxt) if x.get("id") == item["id"]), None)
            if fresh:
                if fresh.get("user_booked"):
                    return "BOOKED"
                if fresh.get("user_in_standby"):
                    return "WAITLIST"
                if fresh.get("free") == 0 and not standby_tried:
                    standby_tried = True
                    try:
                        call("POST", "/api/v2/scheduleStandBy/insert", token, body, ctx["hdr"])
                        return "WAITLIST"
                    except ApiError as e:
                        if e.status == 425:
                            return "WAITLIST"
                        log("standby failed:", e)
        time.sleep(1)
    return "FAILED"


def save_cfg(cfg, before):
    if json.dumps(cfg, sort_keys=True) != before:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
            f.write("\n")
        log("bookings.json updated")


def main(mode):
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    before = json.dumps(cfg, sort_keys=True)
    tz = ZoneInfo(cfg.get("timezone", "Asia/Jerusalem"))
    open_h = float(cfg.get("open_hours_before", 48))
    now = datetime.now(tz)

    # drop one-off requests for days that are over
    cfg["classes"] = [c for c in cfg.get("classes", []) if "date" not in c or c["date"] >= now.date().isoformat()]
    if mode in ("run", "telegram"):
        poll_telegram(cfg, now, tz, open_h)
    save_cfg(cfg, before)
    if mode == "telegram":
        return 0
    before = json.dumps(cfg, sort_keys=True)

    days = int(open_h // 24) + 2
    targets = expand_targets(cfg, now, days)
    if not targets:
        log("nothing configured in bookings.json")
        return 0
    if mode == "run":  # do not bother Arbox unless some registration window is near
        def near(tg_):
            start = datetime.strptime(f"{tg_['date']} {tg_['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
            wait = (start - timedelta(hours=open_h) - now).total_seconds()
            return start > now and (tg_["force"] or -CATCHUP <= wait <= WAIT_MAX)
        if not any(near(x) for x in targets):
            log("no registration window nearby, nothing to do")
            return 0

    token = login()
    try:
        ctx = discover(token, cfg.get("gym", ""))
    except ApiError as e:
        if e.status == 401:
            raise SystemExit("Token rejected (401): generate a new ARBOX_TOKEN.")
        raise
    mid = cfg.get("membership_user_id") or find_membership(token, ctx, verbose=(mode == "check"))
    if not mid:
        raise SystemExit("Could not find your membership id. Put it in bookings.json as membership_user_id.")
    log("membership id found")

    d_from = now.date().isoformat()
    d_to = (now + timedelta(days=days + 1)).date().isoformat()
    items = fetch_schedule(token, ctx, d_from, d_to)
    log(f"{len(items)} classes loaded, {len(targets)} wanted")

    jobs = []
    for tg_ in targets:
        date, t, name, entry = tg_["date"], tg_["time"], tg_["name"], tg_["entry"]
        start = datetime.strptime(f"{date} {t}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        if start <= now:
            continue
        item = match(items, date, t, name)
        open_at = start - timedelta(hours=open_h)
        wait = (open_at - now).total_seconds()
        if not item:
            if wait <= WAIT_MAX:
                log(f"{date} {t}: no matching class found")
                if "date" in entry and wait < -CATCHUP and mode == "run" and entry in cfg["classes"]:
                    cfg["classes"].remove(entry)  # tell you once, then drop it
                    notify(f"❌ I could not find a class on {date} {t}, so I removed the request. "
                           "Check the time or class name and send it again.")
            continue
        if item.get("user_booked") or item.get("user_in_standby"):
            log(f"{date} {t}: already booked or on the waitlist")
            if "date" in entry and entry in cfg["classes"]:
                cfg["classes"].remove(entry)  # one-off request is satisfied
            continue
        if wait > WAIT_MAX:
            log(f"{date} {t}: opens in {wait/3600:.1f} h")
            continue
        if wait < -CATCHUP and not tg_["force"]:  # opened long ago: leave it (so a class you cancel is not re-booked)
            log(f"{date} {t}: window opened {-wait/3600:.1f} h ago, not touching it")
            continue
        jobs.append((open_at, date, t, item, entry))

    failed = False
    for open_at, date, t, item, entry in sorted(jobs, key=lambda j: j[0]):
        wait = (open_at - datetime.now(tz)).total_seconds()
        if mode == "check":
            log(f"{date} {t}: WOULD book (window opens in {wait:.0f}s), id {item['id']}, free {item.get('free')}")
            continue
        if wait > 0:
            log(f"{date} {t}: sleeping {wait:.0f}s until the window opens")
            time.sleep(max(0, wait - STRIKE_OFFSET))
        result = strike(token, ctx, mid, item, date)
        log(f"{date} {t}: {result}")
        icon = {"BOOKED": "✅ Booked", "WAITLIST": "⏳ Waitlisted", "FAILED": "❌ Could not book"}[result]
        notify(f"{icon}: {date} {t}")
        if result in ("BOOKED", "WAITLIST") and "date" in entry and entry in cfg["classes"]:
            cfg["classes"].remove(entry)
        failed |= result == "FAILED"
    save_cfg(cfg, before)
    return 1 if failed else 0


if __name__ == "__main__":
    m = sys.argv[1] if len(sys.argv) > 1 else "run"
    if m not in ("run", "check", "telegram"):
        raise SystemExit("usage: arbox_bot.py [run|check|telegram]")
    try:
        sys.exit(main(m))
    except ApiError as e:
        if e.status == 401:
            notify("Arbox bot: login token rejected (401). Generate a new token.")
            raise SystemExit("Token rejected (401): generate a new ARBOX_TOKEN.")
        raise SystemExit(f"API error: {e}")
