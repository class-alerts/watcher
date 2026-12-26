#!/usr/bin/env python3
"""
Padel clinic watcher.

Reads each clinic's public page on bookings.padel.haus (no login). Every page lists
upcoming sessions marked "full" or "open". When a session in your time windows flips
from full to open, it sends a push notification.

All personal settings come from one environment variable (a GitHub secret),
PADEL_CONFIG, so nothing about who is watching appears in the public repo:

{
  "ntfy_topic": "your-private-topic",
  "programs": [{"location": "Williamsburg", "url": "https://bookings.padel.haus/programs/..."},
               {"location": "Greenpoint",   "url": "https://bookings.padel.haus/programs/..."}],
  "windows": [{"days": ["Sat", "Sun"]},
              {"days": ["Mon", "Tue", "Wed", "Thu"], "from": "18:00"}]
}

Usage: python3 padel.py --minutes 14   |   --once   |   --test
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "padel_state.json"
TZ = ZoneInfo("America/New_York")
INTERVAL = 180
MIN_LEAD_MIN = 30

CFG = json.loads(os.environ.get("PADEL_CONFIG") or "{}")
TOPIC = CFG.get("ntfy_topic", "")
PROGRAMS = CFG.get("programs", [])
WINDOWS = CFG.get("windows", [])

DATE_RE = re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), ([A-Z][a-z]{2}) (\d{1,2})$")
TIME_RE = re.compile(r"^(\d{1,2}:\d{2} [AP]M)\s*-\s*(\d{1,2}:\d{2} [AP]M)$")
STATUS = {"open", "full"}


def log(msg):
    print(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S} [padel] {msg}", flush=True)


def in_window(start):
    if not WINDOWS:
        return True
    dow, hhmm = start.strftime("%a"), start.strftime("%H:%M")
    return any(dow in w.get("days", [dow]) and w.get("from", "00:00") <= hhmm <= w.get("to", "23:59")
               for w in WINDOWS)


def parse_sessions(text, today=None):
    """Page text -> list of (start datetime, 'open'|'full')."""
    today = today or dt.datetime.now(TZ).date()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    out = []
    for i, line in enumerate(lines):
        d = DATE_RE.match(line)
        if not d or i + 1 >= len(lines):
            continue
        t = TIME_RE.match(lines[i + 1])
        if not t:
            continue
        status = next((l.lower() for l in lines[i + 2:i + 6] if l.lower() in STATUS), None)
        if not status:
            continue
        month = dt.datetime.strptime(d.group(2), "%b").month
        year = today.year + (1 if month < today.month else 0)
        start = dt.datetime.strptime(f"{year}-{month}-{d.group(3)} {t.group(1)}",
                                     "%Y-%m-%d %I:%M %p").replace(tzinfo=TZ)
        out.append((start, status))
    return out


UA = "ClassAlertsWatcher/0.1 (personal clinic-alert test, about 4 requests/hour; +https://github.com/class-alerts/watcher)"


def html_to_text(html):
    import html as h
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(div|p|span|li|h\d|td|tr|a)>", "\n", html)
    return h.unescape(re.sub(r"<[^>]+>", "", html))


def scrape_http():
    """One honest, clearly identified GET per clinic page. Stops if the site challenges it."""
    out, challenged = {}, False
    for prog in PROGRAMS:
        loc, url = prog.get("location", "Padel"), prog["url"]
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
            with urllib.request.urlopen(req, timeout=30) as r:
                body, code = r.read().decode("utf-8", "replace"), r.status
        except urllib.error.HTTPError as e:
            body, code = e.read().decode("utf-8", "replace"), e.code
        except Exception as e:
            log(f"{loc}: request failed ({type(e).__name__})")
            continue
        if "Just a moment" in body or "challenge-platform" in body or code in (403, 429, 503):
            log(f"{loc}: HTTP {code}, site challenged the request - respecting that, not retrying")
            challenged = True
            break
        sessions = parse_sessions(html_to_text(body))
        log(f"{loc}: HTTP {code}, allowed, {len(sessions)} session dates found in page")
        out[(loc, url)] = sessions
    return out, challenged


def scrape():
    """Returns {(location, url): [(start, status), ...]}; a failed page is left out."""
    from playwright.sync_api import sync_playwright
    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(timezone_id="America/New_York")
        for prog in PROGRAMS:
            loc, url = prog.get("location", "Padel"), prog["url"]
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.get_by_text("Event Dates").first.wait_for(timeout=45000)
                page.wait_for_timeout(1500)
                out[(loc, url)] = parse_sessions(page.inner_text("body"))
            except Exception as e:
                try:
                    title = page.title()[:60]
                    snippet = " ".join(page.inner_text("body").split())[:160]
                except Exception:
                    title, snippet = "?", "?"
                log(f"{loc}: read failed ({type(e).__name__}) | page title: {title!r} | page starts: {snippet!r}")
        browser.close()
    return out


def notify(title, body, url):
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"),
        headers={"Title": title, "Click": url, "Priority": "high", "Tags": "tennis"})
    urllib.request.urlopen(req, timeout=15).read()


def check():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    prev, alerts_total = state.get("status", {}), state.get("alerts", 0)
    now = dt.datetime.now(TZ)
    pages, challenged = scrape_http() if "--http" in sys.argv else (scrape(), False)
    if challenged:
        STATE_FILE.write_text(json.dumps({**state, "challenged_at": now.isoformat()}, indent=1))
        return
    cur, alerts, full, watched = {}, 0, 0, 0
    for (loc, url), sessions in pages.items():
        if not sessions:
            log(f"{loc}: page read but no dates found - the clinic link may have changed (new season?)")
        for start, status in sessions:
            if start <= now:
                continue
            k = f"{url}|{start.isoformat()}"
            cur[k] = status
            if not in_window(start):
                continue
            watched += 1
            full += status == "full"
            lead_min = (start - now).total_seconds() / 60
            if prev.get(k) == "full" and status == "open" and lead_min >= MIN_LEAD_MIN:
                hrs = lead_min / 60
                body = (f"High Beginner clinic has a spot. Starts in {hrs:.1f} hrs"
                        + (" (inside the 48-hr cancellation window)" if hrs < 48 else "")
                        + ". Tap to book")
                notify(f"Padel clinic open: {start:%a %b %-d, %-I:%M %p}, {loc}", body, url)
                alerts += 1
    # keep last-known status for pages that failed this round
    read_urls = {u for (_, u) in pages}
    for k, v in prev.items():
        if k.split("|", 1)[0] not in read_urls:
            cur.setdefault(k, v)
    if not pages:
        log("WARNING: no clinic pages read")
        cur = prev
    STATE_FILE.write_text(json.dumps({"status": cur, "alerts": alerts_total + alerts}, indent=1))
    log(f"read {len(pages)} clinic pages, {watched} sessions in your times, {full} full, "
        f"{alerts} alert(s) | TALLY: {alerts_total + alerts} padel alerts so far")


def main():
    if not TOPIC or not PROGRAMS:
        log("PADEL_CONFIG not set - skipping")
        return
    if "--test" in sys.argv:
        notify("Padel watcher is set up", "You'll get a push like this when a full clinic opens up", "https://bookings.padel.haus/")
        log("test notification sent")
        return
    if "--once" in sys.argv:
        check()
        return
    deadline = time.time() + 60 * float(sys.argv[sys.argv.index("--minutes") + 1]) if "--minutes" in sys.argv else None
    while deadline is None or time.time() < deadline:
        t0 = time.time()
        try:
            check()
        except Exception as e:
            log(f"check failed: {type(e).__name__}")
        time.sleep(max(5, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
