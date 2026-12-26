#!/usr/bin/env python3
"""
Padel clinic watcher.

Reads the public "On This Week" schedule on padel.haus (no login) and sends a
push notification when a matching clinic goes from "0 spots left" to having a spot.

All personal settings come from one environment variable (a GitHub secret),
PADEL_CONFIG, so nothing about who is watching appears in the public repo:

{
  "ntfy_topic": "your-private-topic",
  "locations": ["WILLIAMSBURG", "GREENPOINT"],     # tab names on padel.haus
  "title_regex": "High Beginner",                 # which clinics
  "types": ["Clinic"],                            # Clinic / Special Programs
  "windows": [{"days": ["Sat", "Sun"]},
              {"days": ["Mon", "Tue", "Wed", "Thu"], "from": "18:00"}],
  "days_ahead": 14
}

Usage: python3 padel.py --minutes 14   |   --once   |   --test
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "padel_state.json"
TZ = ZoneInfo("America/New_York")
SITE = "https://www.padel.haus/"
INTERVAL = 180
MIN_LEAD_MIN = 30

CFG = json.loads(os.environ.get("PADEL_CONFIG") or "{}")
TOPIC = CFG.get("ntfy_topic", "")
LOCATIONS = CFG.get("locations", [])
TITLE_RE = re.compile(CFG.get("title_regex", "."), re.I)
TYPES = [t.lower() for t in CFG.get("types", ["Clinic"])]
WINDOWS = CFG.get("windows", [])
DAYS_AHEAD = int(CFG.get("days_ahead", 14))

TIME_RE = re.compile(r"(\d{1,2}:\d{2} [AP]M)\s*-\s*(\d{1,2}:\d{2} [AP]M)")
SPOTS_RE = re.compile(r"(\d+)\s+spots?\s+left", re.I)


def log(msg):
    print(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S} [padel] {msg}", flush=True)


def wanted(c):
    if c["type"].lower() not in TYPES or not TITLE_RE.search(c["title"]):
        return False
    if not WINDOWS:
        return True
    dow, hhmm = c["start"].strftime("%a"), c["start"].strftime("%H:%M")
    return any(dow in w.get("days", [dow]) and w.get("from", "00:00") <= hhmm <= w.get("to", "23:59")
               for w in WINDOWS)


def parse_row(text, day):
    """One schedule row's text -> class dict (or None)."""
    t = TIME_RE.search(text)
    if not t:
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    start = dt.datetime.strptime(f"{day} {t.group(1)}", "%Y-%m-%d %I:%M %p").replace(tzinfo=TZ)
    s = SPOTS_RE.search(text)
    spots = int(s.group(1)) if s else (0 if re.search(r"\bfull\b|waitlist", text, re.I) else None)
    ctype = next((l for l in lines if l.lower() in ("clinic", "special programs", "special program",
                                                     "corporate / private event")), "")
    return {"start": start, "spots": spots, "type": ctype}


def scrape_location(page, loc):
    """Click a location tab and read DAYS_AHEAD days of its schedule widget."""
    page.get_by_role("tab", name=loc).click()
    inner = (page.get_by_role("tabpanel", name=loc)
             .frame_locator("iframe").first.frame_locator("iframe").first)
    buttons = inner.get_by_role("button", name=re.compile(r"^\d{1,2}$"))
    buttons.first.wait_for(timeout=30000)
    out = []
    day = dt.datetime.now(TZ).date()
    for i in range(min(buttons.count(), DAYS_AHEAD)):
        b = buttons.nth(i)
        n = int(b.inner_text().strip())
        for _ in range(4):                      # align the button's number with a real date
            if day.day == n:
                break
            day += dt.timedelta(days=1)
        b.click()
        inner.locator("table, :text('No clinics available')").first.wait_for(timeout=15000)
        page.wait_for_timeout(1200)            # let the list re-render for the new date
        rows = inner.locator("table tr")
        for r in range(rows.count()):
            row = rows.nth(r)
            c = parse_row(row.inner_text(), day)
            if not c:
                continue
            h = row.locator("h1")
            c["title"] = h.first.inner_text().strip() if h.count() else ""
            a = row.locator("a")
            href = a.first.get_attribute("href") if a.count() else None
            origin = row.evaluate("el => el.ownerDocument.location.origin")
            c["url"] = (origin + href) if href and href.startswith("/") else (href or SITE)
            c["location"] = loc.title()
            out.append(c)
        day += dt.timedelta(days=1)
    return out


def scrape():
    from playwright.sync_api import sync_playwright
    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(timezone_id="America/New_York", viewport={"width": 1280, "height": 1600})
        page.goto(SITE, wait_until="domcontentloaded", timeout=60000)
        page.get_by_role("tablist").first.scroll_into_view_if_needed(timeout=30000)
        for loc in LOCATIONS:
            try:
                out.extend(scrape_location(page, loc))
            except Exception as e:
                log(f"{loc.title()}: read failed ({type(e).__name__})")
        browser.close()
    return out


def notify(title, body, url):
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"),
        headers={"Title": title, "Click": url, "Priority": "high", "Tags": "tennis"})
    urllib.request.urlopen(req, timeout=15).read()


def key(c):
    return f"{c['location']}|{c['start'].isoformat()}|{c['title']}"


def check():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    prev, alerts_total = state.get("spots", {}), state.get("alerts", 0)
    now = dt.datetime.now(TZ)
    classes = scrape()
    cur, alerts, full = {}, 0, 0
    for c in classes:
        if c["spots"] is None or c["start"] <= now:
            continue
        k = key(c)
        cur[k] = c["spots"]
        if not wanted(c):
            continue
        full += c["spots"] == 0
        lead_min = (c["start"] - now).total_seconds() / 60
        if prev.get(k) == 0 and c["spots"] > 0 and lead_min >= MIN_LEAD_MIN:
            when = c["start"].strftime("%a %b %-d, %-I:%M %p")
            hrs = lead_min / 60
            body = (f"{c['title']}: {c['spots']} spot{'s' if c['spots'] > 1 else ''} left. "
                    f"Starts in {hrs:.1f} hrs"
                    + (" (inside the 48-hr cancellation window)" if hrs < 48 else "")
                    + ". Tap to book")
            notify(f"Padel clinic open: {when}, {c['location']}", body, c["url"])
            alerts += 1
    if classes and not cur:
        log("WARNING: rows found but none parsed - the page layout may have changed")
    if not classes:
        log("WARNING: no sessions read")
    STATE_FILE.write_text(json.dumps({"spots": cur or prev, "alerts": alerts_total + alerts}, indent=1))
    log(f"read {len(cur)} sessions, {full} matching clinics full, {alerts} alert(s) | "
        f"TALLY: {alerts_total + alerts} padel alerts so far")


def main():
    if not TOPIC or not LOCATIONS:
        log("PADEL_CONFIG not set - skipping")
        return
    if "--test" in sys.argv:
        notify("Padel watcher is set up", "You'll get a push like this when a full clinic opens up", SITE)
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
