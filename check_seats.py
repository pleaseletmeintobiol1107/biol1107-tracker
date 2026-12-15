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
# Term codes (UConn class search): Fall 2026 = 1268, Winter 2027 = 1271,
# Spring 2027 = 1273. Set the term in the workflow file, not here.
TERM_CODE = os.environ.get("TERM_CODE", "1273")
SUBJECT = os.environ.get("SUBJECT", "BIOL")
NUMBER = os.environ.get("COURSE_NUMBER", "1107")
COURSE_CODE = f"{SUBJECT} {NUMBER}"
# Optional: only track sections whose campus name contains this text
# (for example "Storrs"). Leave empty to track every campus.
CAMPUS_FILTER = os.environ.get("CAMPUS_FILTER", "").strip().lower()


def parse_crn_list(text):
    """'7770-7772, 7775, 7784' -> {'7770','7771','7772','7775','7784'}"""
    out = set()
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
            if b < a or b - a > 500:
                raise ValueError(f"Bad CRN range: {part}")
            out.update(str(n) for n in range(a, b + 1))
        else:
            out.add(str(int(part)))
    return out


# Lab-watch mode: if WATCH_CRNS is set, ONLY those sections are tracked and you
# get a push whenever one of them opens. LECTURE_CRN is just used to check that
# the labs you listed are really linked to your lecture.
WATCH_CRNS = parse_crn_list(os.environ.get("WATCH_CRNS", ""))
LECTURE_CRN = os.environ.get("LECTURE_CRN", "").strip()
CONFIG = f"{TERM_CODE}|{LECTURE_CRN}|{','.join(sorted(WATCH_CRNS))}|{CAMPUS_FILTER}"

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
    if isinstance(result, dict) and result.get("fatal"):
        raise RuntimeError(
            f"UConn's class search has no data for term {TERM_CODE} yet "
            f"(server said: {str(result['fatal'])[:120]})"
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


def campus_of(details):
    camp = strip_tags(str(details.get("camp_html", "")))
    return camp.split(" (")[0].strip()


def describe(section, details=None):
    kind = classify(section)
    meets = strip_tags(str(section.get("meets", "")))
    bits = [f"{kind} {section.get('no', '?')} (CRN {section.get('crn', '?')})"]
    if meets:
        bits.append(meets)
    if details:
        campus = campus_of(details)
        if campus:
            bits.append(campus)
    return ", ".join(bits)


def linked_crns(details):
    return [c.strip() for c in str(details.get("linked_crns", "")).split(",") if c.strip()]


def open_pairs(sections):
    """
    Complete, enrollable combinations: an open lecture plus an open lab that is
    linked to THAT lecture. Returns a set of (lecture_crn, lab_crn).
    """
    pairs = set()
    open_labs = [c for c, i in sections.items() if i.get("open") and i.get("kind") == "lab"]
    for crn, info in sections.items():
        if not (info.get("open") and info.get("kind") == "lecture"):
            continue
        links = info.get("links") or []
        if links:
            candidates = [l for l in links if l in open_labs]
        else:
            candidates = open_labs  # no link info available: any open lab
        for lab in candidates:
            pairs.add((crn, lab))
    return pairs


def read_all(on_section=None):
    """Fetch every tracked section. Returns (current, unknown_crns)."""
    sections = fetch_sections()
    if not sections:
        raise RuntimeError(f"No {COURSE_CODE} sections found for term {TERM_CODE}")
    if WATCH_CRNS:
        present = {str(x.get("crn")) for x in sections}
        missing = sorted(WATCH_CRNS - present)
        if missing:
            print(f"[warn] watched CRNs not found in the class search (cancelled or wrong term?): {missing}")
        sections = [x for x in sections if str(x.get("crn")) in WATCH_CRNS]
        if not sections:
            raise RuntimeError("None of the watched CRNs were found in the class search")
    current, unknown = {}, []
    for sec in sections:
        details = fetch_details(sec)
        time.sleep(0.4)
        if CAMPUS_FILTER and CAMPUS_FILTER not in strip_tags(str(details.get("camp_html", ""))).lower():
            continue
        is_open, seats, how = section_status(sec, details)
        if on_section:
            on_section(sec, details, is_open, seats, how)
        crn = str(sec.get("crn"))
        if is_open is None:
            unknown.append(crn)
            continue
        current[crn] = {
            "open": is_open,
            "seats": seats,
            "kind": classify(sec),
            "label": describe(sec, details),
            "links": linked_crns(details),
        }
    return current, unknown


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
    """Print the terms UConn's class search currently offers."""
    try:
        status, ctype, text = raw_request(
            "https://classes.uconn.edu/", headers={"User-Agent": BROWSER_UA, "Accept": "text/html"}
        )
        terms = re.findall(r'<option[^>]*value="(\d{4})"[^>]*>([^<]*)</option>', text)
        print(f"[probe] terms offered by the class search page: {terms}\n")
    except Exception as e:
        print(f"[probe] could not read the home page: {e}\n")


def run_test():
    ok = notify(
        "BIOL 1107 tracker test",
        "If you can see this, push notifications are working.",
        priority=3,
        tags="white_check_mark",
    )
    print(f"\nTerm code: {TERM_CODE}   Course: {COURSE_CODE}   Campus filter: {CAMPUS_FILTER or '(none)'}")
    print(f"Test push sent: {ok}\n")
    probe()

    def show(sec, details, is_open, seats, how):
        label = "OPEN" if is_open else ("CLOSED" if is_open is False else "UNKNOWN")
        n_links = len(linked_crns(details))
        print(f"  {describe(sec, details):70s} {label:8s} seats={seats} links={n_links}")

    try:
        current, unknown = read_all(on_section=show)
    except Exception as e:
        print(f"\nFAILED: {e}")
        return 1

    n_open = sum(1 for i in current.values() if i["open"])
    print(f"\n{len(current)} sections tracked, {n_open} open, {len(unknown)} unreadable {unknown or ''}")

    if WATCH_CRNS:
        check_lecture_links(current)
    else:
        pairs = sorted(open_pairs(current))
        print(f"Complete lecture+lab combinations open right now: {len(pairs)}")
        for lec, lab in pairs[:10]:
            print(f"   {current[lec]['label']}  +  {current[lab]['label']}")
    return 0


def check_lecture_links(current):
    """Test-mode check: are the watched labs really linked to LECTURE_CRN?"""
    if not LECTURE_CRN:
        print("(No LECTURE_CRN set, so link check skipped.)")
        return
    rows = fetch_sections()
    lec = next((r for r in rows if str(r.get("crn")) == LECTURE_CRN), None)
    if lec is None:
        print(f"WARNING: lecture CRN {LECTURE_CRN} was not found for term {TERM_CODE}.")
        return
    details = fetch_details(lec)
    linked = set(linked_crns(details))
    print(f"\nYour lecture: {describe(lec, details)}")
    print(f"Labs linked to it: {len(linked)}")
    bad = sorted(c for c in WATCH_CRNS if c not in linked)
    if bad:
        print(f"WARNING: these watched CRNs are NOT linked to your lecture: {bad}")
    else:
        print("All watched labs are linked to your lecture.")
    unwatched_open = sorted(c for c in linked - WATCH_CRNS)
    if unwatched_open:
        print(f"(Linked labs you are not watching: {unwatched_open})")


def pair_text(current, pairs, limit=3):
    lines = []
    for lec, lab in pairs[:limit]:
        lines.append(f"Lecture: {current[lec]['label']}\nLab: {current[lab]['label']}")
    if len(pairs) > limit:
        lines.append(f"...and {len(pairs) - limit} more combination(s)")
    return "\n\n".join(lines)


def run_check():
    state = load_state()
    if state is not None and state.get("config") != CONFIG:
        print("[info] settings changed since the last run, starting fresh.")
        state = None
    first_run = state is None
    state = state or {"sections": {}, "fails": 0}
    state["config"] = CONFIG
    prev = state.get("sections", {})

    try:
        current, unknown = read_all()
        if unknown:
            raise RuntimeError(f"Could not read seat status for CRNs: {', '.join(unknown)}")
        if not current:
            raise RuntimeError("No sections matched (check CAMPUS_FILTER / term)")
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
        info for crn, info in current.items()
        if info["open"] and not prev.get(crn, {}).get("open", False)
    ]
    if WATCH_CRNS:
        if first_run:
            n_open_now = sum(1 for i in current.values() if i["open"])
            notify(
                "BIOL 1107 lab tracker is running",
                f"Watching {len(current)} labs for your lecture. Open right now: {n_open_now}. "
                "You will be alerted when one of them opens.",
                priority=2,
                tags="eyes",
            )
        if newly_open:
            lines = []
            for info in newly_open[:8]:
                seat_txt = f"{info['seats']} seat(s)" if info["seats"] is not None else "seat open"
                lines.append(f"{info['label']}: {seat_txt}")
            if len(newly_open) > 8:
                lines.append(f"...and {len(newly_open) - 8} more")
            notify(
                "BIOL 1107 LAB OPENED - swap now",
                "\n".join(lines) + "\n\nOpen Student Admin and swap into it before it is gone.",
                priority=5,
                tags="rotating_light,bell",
            )
        else:
            print("[ok] no newly opened labs.")
        state["sections"] = current
        save_state(state)
        return 0

    pairs_now = sorted(open_pairs(current))
    new_pairs = sorted(set(pairs_now) - open_pairs(prev))

    if first_run:
        n_lec = sum(1 for i in current.values() if i["kind"] == "lecture")
        n_lab = sum(1 for i in current.values() if i["kind"] == "lab")
        notify(
            "BIOL 1107 tracker is running",
            f"Watching {n_lec} lecture and {n_lab} lab sections. "
            f"Open lecture+lab combinations right now: {len(pairs_now)}. "
            "You will be alerted when a seat opens.",
            priority=2,
            tags="eyes",
        )

    if new_pairs:
        notify(
            "BIOL 1107: LECTURE + LAB OPEN - REGISTER NOW",
            pair_text(current, new_pairs) + "\n\nThese two go together, so you can complete enrollment. Go!",
            priority=5,
            tags="rotating_light,tada",
        )
    elif newly_open:
        shown = "\n".join(i["label"] for i in newly_open[:6])
        if len(newly_open) > 6:
            shown += f"\n...and {len(newly_open) - 6} more"
        if pairs_now:
            note = "A working lecture+lab combination may already be open, so check now."
        else:
            note = "No complete lecture+lab combination is open yet."
        notify("BIOL 1107: a seat opened", f"{shown}\n{note}", priority=4, tags="bell")
    else:
        print("[ok] no newly opened sections.")

    state["sections"] = current
    save_state(state)
    return 0


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(run_test())
    sys.exit(run_check())
