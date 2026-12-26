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
INTERVAL = int(CONFIG.get("check_every_seconds", 180))
MIN_LEAD = int(CONFIG.get("min_minutes_before_class", 45))
# Extra public studios watched only to measure how often spots open and how fast they go.
# The alert studio (from the STUDIO_URL secret) is tracked too, under a neutral label.
TRACK = CONFIG.get("track_studios", [])
ALERT_LABEL = "alert studio"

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

def scrape_studio(page, url):
    out = []
    page.goto(url, wait_until="networkidle", timeout=60000)
    panel = page.locator("h3:has-text('Schedule')").first.locator("xpath=..")
    panel.wait_for(timeout=30000)
    buttons = page.get_by_role("button", name=DAY_BTN_RE)
    n = min(buttons.count(), DAYS_AHEAD)
    for i in range(n):
        btn = buttons.nth(i)
        want_day = DAY_BTN_RE.match(btn.inner_text().replace("\n", " ").strip())
        btn.click()
        text = ""
        # wait until the panel shows the clicked date
        for _ in range(20):
            page.wait_for_timeout(300)
            text = panel.inner_text()
            if want_day and re.search(rf"^(January|February|March|April|May|June|July|August|September|October|November|December) {int(want_day.group(2))}$", text, re.M):
                break
        out.extend(parse_day(text))
    return out


def scrape_all(studios):
    """studios: list of (label, url). Returns {label: [classes]}; a studio that fails is skipped."""
    from playwright.sync_api import sync_playwright
    result = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(timezone_id="America/New_York")
        for label, url in studios:
            try:
                result[label] = scrape_studio(page, url)
            except Exception as e:
                print(f"  {label}: scrape failed ({type(e).__name__})", flush=True)
        browser.close()
    return result


# ---------- alerts & state ----------

def notify(title, body):
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"),
        headers={"Title": title, "Click": URL, "Priority": "high", "Tags": "muscle"})
    urllib.request.urlopen(req, timeout=15).read()


def key(c):
    return f"{c['start'].isoformat()}|{c['name']}"


def median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def summarize(events, now):
    """One-line aggregate of openings. No class details, safe for a public log."""
    closed = [e for e in events if e.get("closed_at")]
    total, late = len(events), sum(1 for e in events if e["lead_hrs"] < 10)
    mins = [e["minutes_open"] for e in closed]
    fast = sum(1 for m in mins if m <= 6)
    still = sum(1 for e in events if not e.get("closed_at") and not e.get("expired"))
    expired = sum(1 for e in events if e.get("expired"))
    per = {}
    for e in events:
        per[e["studio"]] = per.get(e["studio"], 0) + 1
    med = median(mins)
    return (f"OPENINGS: {total} total ({late} inside 10h, {total - late} earlier) | "
            f"taken again: {len(closed)}, median open " + (f"{med:.0f} min" if med is not None else "n/a") + f", gone within 6 min {fast}/{len(closed)} | "
            f"open until class started: {expired} | still open now: {still} | per studio: "
            + ", ".join(f"{k} {v}" for k, v in sorted(per.items()))) if total else "OPENINGS: none yet"


def check():
    raw = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if "classes" not in raw:          # older state format held only the class map
        raw = {"classes": raw, "alerts": [], "since": None}
    alert_log = raw.get("alerts", [])
    events = raw.get("events", [])
    tracked = raw.get("tracked", {})      # studio label -> {class key: open count}
    now = dt.datetime.now(TZ)
    since = raw.get("since") or now.isoformat()
    last_check = raw.get("last_check")

    studios = [(ALERT_LABEL, URL)] + [(t["name"], t["url"]) for t in TRACK]
    scraped = scrape_all(studios)

    # ---- alerts: alert studio only, same rules as before ----
    state = raw["classes"]
    new_state = {}
    alerts = 0
    for c in scraped.get(ALERT_LABEL, []):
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
    if ALERT_LABEL not in scraped:
        new_state = state  # keep old state if the alert studio failed this round

    # ---- tracking: every studio, every class ----
    open_events = {(e["studio"], e["key"]): e for e in events if not e.get("closed_at") and not e.get("expired")}
    new_tracked = dict(tracked)
    for label, classes in scraped.items():
        prev = tracked.get(label, {})
        cur = {}
        for c in classes:
            if c["open"] is None or c["start"] <= now:
                continue
            k = key(c)
            cur[k] = c["open"]
            was = prev.get(k)
            ev = open_events.get((label, k))
            if was == 0 and c["open"] > 0 and ev is None:
                events.append({"studio": label, "key": k, "opened_at": now.isoformat(),
                               "lead_hrs": round((c["start"] - now).total_seconds() / 3600, 2),
                               "spots": c["open"], "prev_check": last_check})
            elif ev is not None and c["open"] == 0:
                opened = dt.datetime.fromisoformat(ev["opened_at"])
                ev["closed_at"] = now.isoformat()
                ev["minutes_open"] = round((now - opened).total_seconds() / 60, 1)
        # openings whose class has now started without filling again
        for (lab, k), ev in open_events.items():
            if lab == label and k not in cur and not ev.get("closed_at"):
                ev["expired"] = True
        new_tracked[label] = cur

    events = events[-3000:]
    STATE_FILE.write_text(json.dumps({"classes": new_state, "alerts": alert_log, "since": since,
                                      "events": events, "tracked": new_tracked,
                                      "last_check": now.isoformat()}, indent=1))
    if not new_state:
        print("WARNING: no classes parsed for the alert studio - the page layout may have changed", flush=True)
    full = sum(1 for v in new_state.values() if v == 0)
    week_ago = (now - dt.timedelta(days=7)).isoformat()
    last7 = sum(1 for a in alert_log if a >= week_ago)
    n_tracked = sum(len(v) for v in new_tracked.values())
    print(f"{now:%Y-%m-%d %H:%M:%S} alert studio: {len(new_state)} classes, {full} full, {alerts} alert(s) | "
          f"TALLY: {len(alert_log)} alerts since {since[:10]}, {last7} in the last 7 days | "
          f"tracking {n_tracked} classes at {len(scraped)} studios", flush=True)
    print("  " + summarize(events, now), flush=True)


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
        t0 = time.time()
        try:
            check()
        except Exception as e:
            # Print only the error type so a public log never shows page details
            print(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S} check failed: {type(e).__name__}", flush=True)
        time.sleep(max(5, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
