#!/usr/bin/env python3
"""
BIOL 1107 seat tracker for UConn (classes.uconn.edu).

Reads the PUBLIC class search (no login, no NetID, no password) and sends a
push notification through ntfy.sh when a closed section opens up.

Usage:
    python check_seats.py          # normal run (what the schedule uses)
    python check_seats.py --test   # sends a test push + prints diagnostics
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ----------------------------- settings -----------------------------------
# Term codes: Fall 2025 = 1258, Spring 2026 = 1262, Fall 2026 = 1268,
# Spring 2027 = 1272, Fall 2027 = 1278 (set in the workflow file, not here).
TERM_CODE = os.environ.get("TERM_CODE", "1272")
SUBJECT = os.environ.get("SUBJECT", "BIOL")
NUMBER = os.environ.get("COURSE_NUMBER", "1107")
COURSE_CODE = f"{SUBJECT} {NUMBER}"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = "https://ntfy.sh"
CLICK_URL = "https://www.studentadmin.uconn.edu"

API = "https://classes.uconn.edu/api/?page=fose&route="
STATE_FILE = Path(__file__).with_name("state.json")
USER_AGENT = "Mozilla/5.0 (personal seat checker; polls once every ~5 minutes)"

# Send a "tracker is broken" push after this many failed runs in a row
# (6 runs is about 30 minutes), then again every 144 failed runs (~12 hours).
FAIL_ALERT_AFTER = 6
FAIL_REMIND_EVERY = 144


# ----------------------------- helpers ------------------------------------
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def browser_headers(extra=None):
    h = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json",
        "Origin": "https://classes.uconn.edu",
        "Referer": "https://classes.uconn.edu/",
        "X-Requested-With": "XMLHttpRequest",
    }
    h.update(extra or {})
    return h


def raw_request(url, body=None, headers=None, timeout=30):
    """Returns (status, content_type, text). Never raises on HTTP errors."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers=headers or browser_headers(), method="POST" if data is not None else "GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", e.read().decode("utf-8", "replace")


def post_json(route, body, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            status, ctype, text = raw_request(API + route, body)
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                snippet = re.sub(r"\s+", " ", text)[:200]
                last_err = f"HTTP {status}, content-type '{ctype}', body starts: {snippet!r}"
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Request to {route} failed: {last_err}")


def strip_tags(text):
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def notify(title, message, priority=4, tags=""):
    """Send a push through ntfy. Returns True on success."""
    print(f"[notify] {title} | {message}")
    if not NTFY_TOPIC:
        print("[notify] NTFY_TOPIC is not set, skipping push.")
        return False
    try:
        req = urllib.request.Request(
            f"{NTFY_SERVER}/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={
                "Title": title,
                "Priority": str(priority),
                "Tags": tags,
                "Click": CLICK_URL,
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20):
            return True
    except Exception as e:  # never let a notification problem crash the run
        print(f"[notify] ntfy failed: {e}")
        return False


# ----------------------------- fetching -----------------------------------
def fetch_sections():
    """Return a list of non-cancelled BIOL 1107 sections from the search API."""
    result = post_json(
        "search",
        {
            "other": {"srcdb": TERM_CODE},
            "criteria": [{"field": "keyword", "value": COURSE_CODE}],
        },
    )
    rows = result.get("results")
    if not isinstance(rows, list):
        raise RuntimeError(f"Unexpected search response: {str(result)[:300]}")

    wanted = COURSE_CODE.replace(" ", "").upper()
    sections = []
    for row in rows:
        code = str(row.get("code", "")).replace(" ", "").upper()
        if code != wanted:
            continue
        if str(row.get("isCancelled", "")).strip() or str(row.get("stat", "")).upper() in ("C", "X"):
            continue
        sections.append(row)
    return sections


def fetch_details(section):
    crn = str(section.get("crn", ""))
    return post_json(
        "details",
        {
            "group": f"code:{section.get('code', COURSE_CODE)}",
            "key": f"crn:{crn}",
            "srcdb": TERM_CODE,
            "matched": f"crn:{crn}",
        },
    )


# ----------------------------- interpreting -------------------------------
def classify(section):
    """'lab' or 'lecture'."""
    schd = str(section.get("schd", "")).upper()
    no = str(section.get("no", "")).upper()
    if "LAB" in schd or no.endswith("L"):
        return "lab"
    return "lecture"


def parse_seats(details):
    """
    Try to work out the number of open seats from the details response.
    Returns (available_or_None, how_it_was_found).
    """
    chunks = []
    for key, val in details.items():
        if key in ("allInGroup", "description", "clssnotes", "notes"):
            continue
        if isinstance(val, str):
            chunks.append(strip_tags(val))
    text = " ".join(chunks)

    m = re.search(r"seats?\s*(?:avail(?:able)?|open|remaining)\D{0,12}(-?\d+)", text, re.I)
    if m:
        return max(int(m.group(1)), 0), "seats-available text"

    m = re.search(r"(?:avail(?:able)?|open|remaining)\s*seats?\D{0,12}(-?\d+)", text, re.I)
    if m:
        return max(int(m.group(1)), 0), "available-seats text"

    m = re.search(r"enrol+ment\D{0,15}(\d+)\s*/\s*(\d+)", text, re.I)
    if m:
        return max(int(m.group(2)) - int(m.group(1)), 0), "enrollment x/y"

    mx = re.search(r"max(?:imum)?\s*enrol+(?:ment|led)?\D{0,12}(\d+)", text, re.I)
    cur = re.search(r"(?<!maximum )(?<!max )\benrol+(?:ment|led)\b\D{0,12}(\d+)", text, re.I)
    if mx and cur:
        return max(int(mx.group(1)) - int(cur.group(1)), 0), "max minus enrolled"

    return None, "not found"


def section_status(section, details):
    """
    Returns (is_open: bool | None, seats: int | None, method: str).
    Prefers real seat numbers; falls back to the section's status flag.
    """
    seats, how = parse_seats(details)
    if seats is not None:
        return seats > 0, seats, how

    stat = str(details.get("stat", section.get("stat", ""))).upper()
    if stat == "A":
        return True, None, "status flag A"
    if stat in ("F", "W"):
        return False, 0, f"status flag {stat}"
    return None, None, "unknown"


def describe(section):
    kind = classify(section)
    meets = strip_tags(str(section.get("meets", "")))
    bits = [f"{kind} {section.get('no', '?')} (CRN {section.get('crn', '?')})"]
    if meets:
        bits.append(meets)
    return ", ".join(bits)


# ----------------------------- state --------------------------------------
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return None


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


# ----------------------------- modes --------------------------------------
def probe():
    """Diagnostics: try several ways of talking to the site and print what comes back."""
    def show(label, status, ctype, text):
        snippet = re.sub(r"\s+", " ", text)[:300]
        print(f"[probe] {label}\n        HTTP {status} | {ctype} | {len(text)} bytes\n        {snippet!r}\n")

    home = "https://classes.uconn.edu/"
    try:
        status, ctype, text = raw_request(home, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"})
        show("GET home page", status, ctype, text)
        scripts = re.findall(r'<script[^>]+src="([^"]+)"', text)
        print(f"[probe] script tags on home page: {scripts}\n")
        for src in scripts[:8]:
            url = src if src.startswith("http") else home.rstrip("/") + "/" + src.lstrip("/")
            if "classes.uconn.edu" not in url and not src.startswith("/"):
                continue
            try:
                st, ct, js = raw_request(url, headers={"User-Agent": BROWSER_UA})
                hits = sorted(set(re.findall(r"[\"'`](/?api/\?[^\"'`]{0,120})", js)))
                hits += sorted(set(re.findall(r"route=\w+", js)))
                print(f"[probe] {url}: HTTP {st}, {len(js)} bytes, api-looking strings: {hits[:15]}")
            except Exception as e:
                print(f"[probe] could not read {url}: {e}")
        print()
    except Exception as e:
        print(f"[probe] GET home failed: {e}\n")

    body = {"other": {"srcdb": TERM_CODE}, "criteria": [{"field": "keyword", "value": COURSE_CODE}]}
    variants = [
        ("POST search (as the script sends it)", API + "search", body),
        ("POST search with keyword in URL", API + "search&keyword=BIOL%201107&srcdb=" + TERM_CODE, body),
        ("POST search by subject", API + "search",
         {"other": {"srcdb": TERM_CODE}, "criteria": [{"field": "subject", "value": SUBJECT}]}),
        ("POST search, other term (Fall 2026)", API + "search",
         {"other": {"srcdb": "1268"}, "criteria": [{"field": "keyword", "value": COURSE_CODE}]}),
    ]
    for label, url, b in variants:
        try:
            st, ct, text = raw_request(url, b)
            show(label, st, ct, text)
        except Exception as e:
            print(f"[probe] {label} failed: {e}\n")


def run_test():
    ok = notify(
        "BIOL 1107 tracker test",
        "If you can see this, push notifications are working.",
        priority=3,
        tags="white_check_mark",
    )
    print(f"\nTerm code: {TERM_CODE}   Course: {COURSE_CODE}")
    print(f"Test push sent: {ok}\n")

    probe()

    try:
        sections = fetch_sections()
    except Exception as e:
        print(f"fetch_sections failed: {e}")
        return 1
    print(f"Found {len(sections)} non-cancelled sections.\n")
    if not sections:
        print("No sections found. Check TERM_CODE and that the course is offered that term.")
        return 1

    first_details = None
    for sec in sections:
        details = fetch_details(sec)
        if first_details is None:
            first_details = details
        is_open, seats, how = section_status(sec, details)
        label = "OPEN" if is_open else ("CLOSED" if is_open is False else "UNKNOWN")
        print(f"  {describe(sec):60s} {label:8s} seats={seats} via {how}")
        time.sleep(0.5)

    print("\n--- raw details for the first section (for debugging) ---")
    print(json.dumps(first_details, indent=2)[:4000])
    return 0


def run_check():
    state = load_state()
    first_run = state is None
    state = state or {"sections": {}, "fails": 0}
    prev = state.get("sections", {})

    try:
        sections = fetch_sections()
        if not sections:
            raise RuntimeError(f"No {COURSE_CODE} sections found for term {TERM_CODE}")

        current = {}
        unknown = []
        for sec in sections:
            crn = str(sec.get("crn"))
            details = fetch_details(sec)
            is_open, seats, how = section_status(sec, details)
            if is_open is None:
                unknown.append(crn)
                continue
            current[crn] = {
                "open": is_open,
                "seats": seats,
                "kind": classify(sec),
                "label": describe(sec),
            }
            time.sleep(0.5)

        if unknown:
            raise RuntimeError(f"Could not read seat status for CRNs: {', '.join(unknown)}")
    except Exception as e:
        state["fails"] = state.get("fails", 0) + 1
        fails = state["fails"]
        print(f"[error] run failed ({fails} in a row): {e}")
        if fails == FAIL_ALERT_AFTER or (fails > FAIL_ALERT_AFTER and (fails - FAIL_ALERT_AFTER) % FAIL_REMIND_EVERY == 0):
            notify(
                "BIOL 1107 tracker is having trouble",
                f"The checker has failed {fails} times in a row, so you are NOT being "
                f"monitored right now. Last error: {str(e)[:200]}. "
                "Check classes.uconn.edu manually and look at the GitHub Actions logs.",
                priority=3,
                tags="warning",
            )
        save_state(state)
        return 0

    # ---- success path ----
    if state.get("fails", 0) >= FAIL_ALERT_AFTER:
        notify("BIOL 1107 tracker recovered", "The checker is working again.", priority=2, tags="white_check_mark")
    state["fails"] = 0

    newly_open = [
        (crn, info)
        for crn, info in current.items()
        if info["open"] and not prev.get(crn, {}).get("open", False)
    ]
    open_kinds = {info["kind"] for info in current.values() if info["open"]}
    prev_open_kinds = {info["kind"] for info in prev.values() if info.get("open")}
    both_now = {"lecture", "lab"} <= open_kinds
    both_before = {"lecture", "lab"} <= prev_open_kinds

    if first_run:
        n_lec = sum(1 for i in current.values() if i["kind"] == "lecture")
        n_lab = sum(1 for i in current.values() if i["kind"] == "lab")
        o_lec = sum(1 for i in current.values() if i["kind"] == "lecture" and i["open"])
        o_lab = sum(1 for i in current.values() if i["kind"] == "lab" and i["open"])
        notify(
            "BIOL 1107 tracker is running",
            f"Watching {n_lec} lecture and {n_lab} lab sections. "
            f"Open right now: {o_lec} lecture, {o_lab} lab. You will be alerted when a seat opens.",
            priority=2,
            tags="eyes",
        )

    if newly_open:
        lines = []
        for crn, info in newly_open:
            seat_txt = f"{info['seats']} seat(s)" if info["seats"] is not None else "seat open"
            lines.append(f"{info['label']}: {seat_txt}")
        body = "\n".join(lines)

        if both_now and not both_before:
            notify(
                "BIOL 1107: LECTURE + LAB BOTH OPEN - REGISTER NOW",
                body + "\nA lecture and a lab are both open. Go register!",
                priority=5,
                tags="rotating_light,tada",
            )
        else:
            missing = ""
            if not both_now:
                need = "lab" if "lecture" in open_kinds else "lecture"
                missing = f"\nStill need an open {need} before you can complete enrollment."
            notify(
                "BIOL 1107: a seat opened",
                body + missing,
                priority=4,
                tags="bell",
            )
    else:
        print("[ok] no newly opened sections.")

    state["sections"] = current
    save_state(state)
    return 0


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(run_test())
    sys.exit(run_check())
