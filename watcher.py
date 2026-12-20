#!/usr/bin/env python3
"""
Class Alerts: fitness class opening watcher.

Reads the public studio schedule page every few minutes and sends a push
notification (via ntfy) when a class that was full ("join waitlist") shows
an open spot. No Solidcore login is used.

Usage:
    python3 watcher.py            # run forever, checking on the configured interval
    python3 watcher.py --once     # single check (handy for cron or testing)
    python3 watcher.py --test     # send a test notification and exit
"""
import datetime as dt
import os
import json
import re
import sys
import time
import traceback
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text())
STATE_FILE = HERE / "state.json"
TZ = ZoneInfo("America/New_York")

# Personal settings can come from environment variables (GitHub secrets) so they never
# appear in a public repo: STUDIO_URL, WATCH_JSON (the "watch" list), NTFY_TOPIC.
URL = os.environ.get("STUDIO_URL") or CONFIG.get("url", "")
TOPIC = os.environ.get("NTFY_TOPIC") or CONFIG["ntfy_topic"]
WATCH = json.loads(os.environ["WATCH_JSON"]) if os.environ.get("WATCH_JSON") else CONFIG.get("watch", [])
DAYS_AHEAD = int(CONFIG.get("days_ahead", 7))
INTERVAL = int(CONFIG.get("check_every_seconds", 120))
MIN_LEAD = int(CONFIG.get("min_minutes_before_class", 45))

TIME_RE = re.compile(r"^(\d{1,2}:\d{2} [AP]M) - (\d{1,2}:\d{2} [AP]M)$")
OPEN_RE = re.compile(r"^(\d+) of (\d+) open$", re.I)
DATE_RE = re.compile(r"^(January|February|March|April|May|June|July|August|September|"
                     r"October|November|December) (\d{1,2})$")
DAY_BTN_RE = re.compile(r"^(Sun|Mon|Tue|Wed|Thu|Fri|Sat) (\d{1,2})$")


# ---------- parsing ----------

def parse_day(text, today=None):
    """Turn the schedule panel's text for one day into a list of classes."""
    today = today or dt.datetime.now(TZ).date()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    day = None
    for l in lines:
        m = DATE_RE.match(l)
        if m:
            month = dt.datetime.strptime(m.group(1), "%B").month
            year = today.year + (1 if month < today.month else 0)
            day = dt.date(year, month, int(m.group(2)))
            break
    if day is None:
        return []

    classes, cur = [], None
    for i, l in enumerate(lines):
        t = TIME_RE.match(l)
        if t:
            if cur:
                classes.append(cur)
            start = dt.datetime.strptime(f"{day} {t.group(1)}", "%Y-%m-%d %I:%M %p").replace(tzinfo=TZ)
            cur = {"start": start, "time": l,
                   "name": lines[i + 1] if i + 1 < len(lines) else "",
                   "coach": "", "open": None, "capacity": None}
            continue
        if not cur:
            continue
        if l.startswith("w/ ") and not cur["coach"]:
            cur["coach"] = l[3:].split(" / ")[0]
        o = OPEN_RE.match(l)
        if o:
            cur["open"], cur["capacity"] = int(o.group(1)), int(o.group(2))
        elif "waitlist" in l.lower() and cur["open"] is None:
            cur["open"] = 0
    if cur:
        classes.append(cur)
    return classes


def wanted(c):
    if not WATCH:
        return True
    dow = c["start"].strftime("%a")
    hhmm = c["start"].strftime("%H:%M")
    return any(dow in w.get("days", [dow]) and w.get("from", "00:00") <= hhmm <= w.get("to", "23:59")
               for w in WATCH)


# ---------- scraping ----------

def scrape():
    from playwright.sync_api import sync_playwright
    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(timezone_id="America/New_York")
        page.goto(URL, wait_until="networkidle", timeout=60000)
        panel = page.locator("h3:has-text('Schedule')").first.locator("xpath=..")
        panel.wait_for(timeout=30000)
        buttons = page.get_by_role("button", name=DAY_BTN_RE)
        n = min(buttons.count(), DAYS_AHEAD)
        for i in range(n):
            btn = buttons.nth(i)
            want_day = DAY_BTN_RE.match(btn.inner_text().replace("\n", " ").strip())
            btn.click()
            # wait until the panel shows the clicked date
            for _ in range(20):
                page.wait_for_timeout(300)
                text = panel.inner_text()
                if want_day and re.search(rf"^(January|February|March|April|May|June|July|August|September|October|November|December) {int(want_day.group(2))}$", text, re.M):
                    break
            out.extend(parse_day(text))
        browser.close()
    return out


# ---------- alerts & state ----------

def notify(title, body):
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"),
        headers={"Title": title, "Click": URL, "Priority": "high", "Tags": "muscle"})
    urllib.request.urlopen(req, timeout=15).read()


def key(c):
    return f"{c['start'].isoformat()}|{c['name']}"


def check():
    raw = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if "classes" not in raw:          # older state format held only the class map
        raw = {"classes": raw, "alerts": [], "since": None}
    state = raw["classes"]
    alert_log = raw.get("alerts", [])
    now = dt.datetime.now(TZ)
    since = raw.get("since") or now.isoformat()
    classes = scrape()
    new_state = {}
    alerts = 0
    for c in classes:
        if c["open"] is None or c["start"] <= now:
            continue
        k = key(c)
        new_state[k] = c["open"]
        was = state.get(k)
        lead_min = (c["start"] - now).total_seconds() / 60
        if was == 0 and c["open"] > 0 and wanted(c) and lead_min >= MIN_LEAD:
            hrs = lead_min / 60
            when = c["start"].strftime("%a %b %-d, %-I:%M %p")
            title = f"Solidcore spot open: {when}"
            body = (f"{c['name']} w/ {c['coach'] or 'coach TBA'}: {c['open']} of {c['capacity']} open. "
                    f"Starts in {hrs:.1f} hrs"
                    + (" (inside 10-hr window: late-cancel fees apply once booked)" if hrs < 10 else "")
                    + ". Tap to book")
            notify(title, body)
            alerts += 1
            alert_log.append(now.isoformat())
    STATE_FILE.write_text(json.dumps({"classes": new_state, "alerts": alert_log, "since": since}, indent=1))
    if not new_state:
        print("WARNING: no classes parsed - the page layout may have changed", flush=True)
    full = sum(1 for v in new_state.values() if v == 0)
    week_ago = (now - dt.timedelta(days=7)).isoformat()
    last7 = sum(1 for a in alert_log if a >= week_ago)
    print(f"{now:%Y-%m-%d %H:%M:%S} checked {len(new_state)} classes, {full} full, {alerts} alert(s) | "
          f"TALLY: {len(alert_log)} alerts since {since[:10]}, {last7} in the last 7 days", flush=True)


def main():
    if "--test" in sys.argv:
        notify("Solidcore watcher is set up", "You'll get a push like this when a full class opens up")
        print("Test notification sent")
        return
    if "--once" in sys.argv:
        check()
        return
    # --minutes N: keep checking for N minutes, then exit (used by GitHub Actions)
    deadline = None
    if "--minutes" in sys.argv:
        deadline = time.time() + 60 * float(sys.argv[sys.argv.index("--minutes") + 1])
    while deadline is None or time.time() < deadline:
        try:
            check()
        except Exception as e:
            # Print only the error type so a public log never shows page details
            print(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S} check failed: {type(e).__name__}", flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
