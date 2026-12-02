#!/usr/bin/env python3
"""Regenerate data/ops.json, the rail on the site.

Publishes from SolarWinds Service Desk: incidents I resolved on the latest
working day, problems I resolved recently, my changes (in flight and recently
done), my releases, and knowledge-base solutions I've written. Open incidents
and open problems are never published, not even as counts. Text is redacted,
then Claude rewrites it into short public-safe wording. Rewritten titles
are cached in the JSON by record and a hash of the source title, so a record
keeps the same public wording until its real title changes.

Env vars:
  SOLARWINDS_API_TOKEN          Service Desk JWT (Bearer)
  ANTHROPIC_IDENTITY_TOKEN      GitHub OIDC token for this run
  ANTHROPIC_FEDERATION_RULE_ID, ANTHROPIC_ORGANIZATION_ID,
  ANTHROPIC_SERVICE_ACCOUNT_ID  Workload identity federation config

  --dry-run   fetch and print counts only; no Claude calls, no file written
"""
import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

SCHOOL_TZ = ZoneInfo("America/Chicago")
API = "https://api.samanage.com"
MY_GROUP_ID = 16556132  # my personal assignee group in Service Desk
MY_USER_ID = 15057749   # my user record (solution author)
MODEL = "claude-haiku-5-5"
MAX_ITEMS = 5
DONE_WINDOW = 14   # days a resolved problem or completed change stays up
INC_WINDOW = 7     # days of resolved incidents shown
OPS_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "ops.json")

# --- redaction, applied before anything leaves this machine for Claude ---
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")
SCHOOL_TERMS = [
    "Bernard Zell Anshe Emet Day School",
    "Bernard Zell",
    "Anshe Emet",
    "bzaeds.org",
    "bernardzell.org",
    "BZAEDS",
]
TAG_RE = re.compile(r"<[^>]+>")
SERIAL_RE = re.compile(r"\b(?=[A-Z0-9]*\d)[A-Z0-9]{10,}\b|\bIT\d{4,}\b")


def redact(text):
    if not text:
        return ""
    text = html.unescape(TAG_RE.sub(" ", text))
    text = EMAIL_RE.sub("[redacted]", text)
    text = PHONE_RE.sub("[redacted]", text)
    text = SERIAL_RE.sub("[redacted]", text)
    for term in SCHOOL_TERMS:
        text = re.sub(re.escape(term), "[redacted]", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


# --- Service Desk ---------------------------------------------------------

def sd_get(path, params=None):
    resp = requests.get(
        f"{API}/{path}",
        headers={
            "X-Samanage-Authorization": f"Bearer {os.environ['SOLARWINDS_API_TOKEN']}",
            "Accept": "application/vnd.samanage.v2.1+json",
        },
        params=params or {},
        timeout=30,
    )
    resp.raise_for_status()
    return resp


def sd_all(path, params=None, max_pages=10):
    out = []
    for page in range(1, max_pages + 1):
        resp = sd_get(path, {**(params or {}), "per_page": 100, "page": page})
        batch = resp.json()
        out.extend(batch)
        if page >= int(resp.headers.get("X-Total-Pages", page)):
            break
    return out


def mine(rec):
    a = rec.get("assignee") or {}
    return a.get("group_id") == MY_GROUP_ID or a.get("id") == MY_GROUP_ID


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(SCHOOL_TZ) if ts else None


def ids(rec, key):
    return [i["id"] for i in (rec.get(key) or []) if i.get("id")]


# --- state mapping into plain ITIL lifecycle words -------------------------

def change_state(c, now):
    s = (c.get("state") or "").lower()
    if "completed" in s:
        return "completed"
    if "closed" in s or "cancel" in s or "reject" in s:
        return "cancelled"
    if "fail" in s or "rollback" in s:
        return "rolled_back"
    start, end = local(c.get("planned_start_at")), local(c.get("planned_end_at"))
    if start and end and start <= now <= end:
        return "in_progress"
    if start and start > now:
        return "scheduled"
    return "planned"


def problem_resolved(p):
    return (p.get("state") or "").lower() in ("closed", "resolved")


def release_done(r):
    s = (r.get("state") or "").lower()
    return "closed" in s or "completed" in s


# --- Claude rewrites -------------------------------------------------------

TITLE_PROMPT = """You shorten an internal IT record title for a school IT \
administrator's public portfolio site. The reader is a peer IT pro.

Rules:
- Stay faithful to the original title. Do not add facts, causes, device types \
or numbers that are not in it.
- Never include a person's name, room, building, mailbox or address, identifiers, \
the school's name, vendor or internal system names other than Apple, Google, \
Jamf, Microsoft and macOS/ChromeOS, or security specifics (keys, passwords, \
network names, policy or profile numbers).
- Anything about students' health, discipline, grades or records: reply {"title": null}.
- 3-8 words, sentence case, no trailing period.

Reply with ONLY a JSON object: {"title": "..."}"""


def ask(client, system, user):
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1500,
        output_config={"effort": "low"},
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    text = "".join(b.text for b in resp.content if b.type == "text")
    m = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        return json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        return {}


def public_title(client, cache, kind, rec):
    """Cached public title, or a new one from Claude. None = skip the record."""
    raw = re.sub(r"^WHD-\d+\s*", "", redact(rec.get("name")))
    key = f"{kind}:{rec['number']}"
    h = hashlib.sha256((TITLE_PROMPT + raw).encode()).hexdigest()[:12]
    hit = cache.get(key)
    if hit and hit.get("h") == h:
        return hit.get("t")
    out = ask(client, TITLE_PROMPT, f"Record type: {kind}\nTitle: {raw}")
    title = (out.get("title") or "").strip() or None
    cache[key] = {"h": h, "t": title}
    return title


INCIDENT_PROMPT = """You turn a school IT administrator's resolved help-desk incident \
into one short, deliberately generic changelog bullet for their public portfolio site, \
first person, past tense, plain language. Generalize hard: a reader should learn the \
kind of work, never the particular case.

Style:
  headline: "Fixed a printing problem on a staff laptop"
  detail: "Traced it to a bad printer setup and fixed it remotely."

Rules:
- Only use facts in the title, request and notes; when in doubt, say less.
- Describe people only by broad role ("a teacher", "a staff member", "a student"), \
never by name, gender pronoun, grade, department or job title.
- Leave out every specific: dates, times, rooms, buildings, floors, device names, \
models, colors, sizes, counts, serials, asset or loaner numbers, OS versions, error \
text, website or app names (other than Apple, Google, Jamf, Microsoft, macOS, ChromeOS), \
the school's name, and security specifics. Say "an app", "a website", "a printer".
- No follow-up plans, promises or ticket housekeeping (merges, logging, notes).
- Anything about students' health, discipline, grades or records: {"headline": null}. \
Routine device work for students (repairs, loaners, apps, accounts) is fine.
- headline: 3-7 words, no trailing period. detail: one sentence, at most 20 words.

Reply with ONLY a JSON object: {"headline": "...", "detail": "..."}"""


def incident_bullet(client, cache, t):
    key = f"inc:{t['number']}"
    if key in cache and (cache[key].get("b") or cache[key].get("v") == 3):
        return cache[key].get("b")
    b, final = _incident_bullet(client, t)
    if final:  # a parse failure is retried next run instead of cached as blank
        cache[key] = {"b": b, "v": 3}
    else:
        print(f"incident bullet: no usable reply, will retry ({t['number']})")
    return b


def _incident_bullet(client, t):
    category = (t.get("category") or {}).get("name", "")
    title = redact(t.get("name"))
    desc = redact(t.get("description_no_html") or t.get("description"))[:800]
    # my public replies carry what I actually did; private notes stay out
    mine_ = [c for c in sd_detail(t).get("comments") or []
             if (c.get("user") or {}).get("id") == MY_USER_ID and not c.get("is_private")]
    replies = " | ".join(redact(c.get("body")) for c in mine_[-2:])
    notes = (redact(t.get("resolution_description")) + " " + replies).strip()[:1500]
    out = ask(client, INCIDENT_PROMPT,
              f"Category: {category}\nTitle: {title}\nRequest: {desc}\nResolution notes: {notes}")
    if "headline" not in out:
        return None, False
    head, detail = (out.get("headline") or "").strip(), (out.get("detail") or "").strip()
    return ({"headline": head, "detail": detail} if head and detail else None), True


_detail = {}


def sd_detail(t):
    """Full incident record (audits, comments), fetched once per run."""
    if t["id"] not in _detail:
        _detail[t["id"]] = sd_get(f"incidents/{t['id']}.json", {"layout": "long"}).json()
    return _detail[t["id"]]


RESOLVED_RE = re.compile(r"'State' changed from '[^']*' to 'Resolved'")


def resolved_on(cache, t):
    """Date the incident was last moved to Resolved, from its audit trail (cached)."""
    key = f"resolved:{t['number']}"
    if key in cache:
        return datetime.fromisoformat(cache[key]).date()
    rec = sd_detail(t)
    hits = [a["created_at"] for a in rec.get("audits") or []
            if RESOLVED_RE.search((a.get("message") or "").replace("\u200b", ""))]
    if not hits:
        return local(t["updated_at"]).date()
    d = max(local(h) for h in hits).date()
    cache[key] = d.isoformat()
    return d


def fetch():
    # updated_at is always >= the resolve time, so anything resolved in the window
    # was also updated in it; the real resolve date comes from the audit trail.
    cutoff = (datetime.now(SCHOOL_TZ) - timedelta(days=INC_WINDOW + 1)).date()
    incidents = [
        t for st in ("Resolved", "Closed")
        for t in sd_all("incidents.json", {"assigned_to[]": MY_GROUP_ID, "state[]": st,
                                           "sort_by": "updated_at", "sort_order": "DESC"}, max_pages=3)
        if t.get("updated_at") and local(t["updated_at"]).date() >= cutoff
    ]
    problems = [p for p in sd_all("problems.json") if mine(p)]
    changes = [c for c in sd_all("changes.json") if mine(c)]
    releases = [r for r in sd_all("releases.json") if mine(r)]
    solutions = [
        s for s in sd_all("solutions.json", {"sort_by": "created_at", "sort_order": "DESC"}, max_pages=3)
        if (s.get("requester") or {}).get("id") == MY_USER_ID and (s.get("state") or "").lower() == "approved"
    ]
    return incidents, problems, changes, releases, solutions


def build(client, cache, now, incidents, problems, changes, releases, solutions):
    cutoff = now.date() - timedelta(days=DONE_WINDOW)
    recent = lambda rec: (local(rec.get("updated_at")) or now).date() >= cutoff

    # public IDs, and which records are published (open problems never are)
    pid = {}
    for p in problems:
        if problem_resolved(p):
            pid[p["id"]] = f"PRB-{p['number']}"
    for c in changes:
        pid[c["id"]] = f"CHG-{c['number']}"
    for r in releases:
        pid[r["id"]] = f"REL-{r['number']}"
    links = lambda rec, key: [pid[i] for i in ids(rec, key) if i in pid]
    release_of = {}
    for r in releases:
        for i in ids(r, "changes"):
            release_of.setdefault(i, []).append(pid[r["id"]])

    # incidents: everything resolved in the last INC_WINDOW days, newest first
    inc_cut = now.date() - timedelta(days=INC_WINDOW)
    inc = sorted(((resolved_on(cache, t), t) for t in incidents), key=lambda x: x[0], reverse=True)
    inc = [(d, t) for d, t in inc if d > inc_cut]
    log, last_day = [], None
    for d, t in inc:
        b = incident_bullet(client, cache, t)
        if b:
            pr = t.get("problem") or t.get("problems") or []
            pr = pr if isinstance(pr, list) else [pr]
            prob = next((pid[x["id"]] for x in pr if isinstance(x, dict) and x.get("id") in pid), None)
            if all(x["headline"].lower() != b["headline"].lower() for x in log):
                log.append({**b, "problem": prob})
            last_day = last_day or d

    out_p = []
    for p in problems:
        if not problem_resolved(p) or not recent(p):
            continue
        title = public_title(client, cache, "problem", p)
        if title:
            out_p.append({"id": pid[p["id"]], "title": title, "incidents": len(ids(p, "incidents")),
                          "changes": links(p, "changes"),
                          "date": local(p["updated_at"]).date().isoformat()})
    out_p.sort(key=lambda x: x["date"], reverse=True)

    out_c, change_state_by_id = [], {}
    for c in changes:
        state = change_state(c, now)
        change_state_by_id[c["id"]] = state
        if state in ("cancelled", "rolled_back") or (state == "completed" and not recent(c)):
            continue
        title = public_title(client, cache, "change", c)
        if not title:
            continue
        start = local(c.get("planned_start_at"))
        out_c.append({"id": pid[c["id"]], "title": title, "state": state,
                      "fixes": links(c, "problems"), "releases": release_of.get(c["id"], []),
                      "incidents": len(ids(c, "incidents")),
                      "start": start.date().isoformat() if start else None,
                      "date": local(c["updated_at"]).date().isoformat() if state == "completed" else None})
    rank = {"in_progress": 0, "scheduled": 1, "planned": 2, "completed": 3}
    out_c.sort(key=lambda x: (rank[x["state"]], "" if x["state"] != "completed" else "~" + x["date"]))

    out_r = []
    for r in releases:
        done = release_done(r)
        if done and not recent(r):
            continue
        title = public_title(client, cache, "release", r)
        if not title:
            continue
        linked = ids(r, "changes")
        out_r.append({"id": pid[r["id"]], "title": title, "done": done, "changes": links(r, "changes"),
                      "changes_done": sum(change_state_by_id.get(i) == "completed" for i in linked),
                      "changes_total": len(linked)})

    out_s = []
    for s in solutions[:MAX_ITEMS]:
        title = public_title(client, cache, "solution", s)
        if title:
            out_s.append({"title": title, "date": local(s["created_at"]).date().isoformat()})

    live = {str(t["number"]) for t in incidents}
    for k in [k for k in cache if k.startswith("incident:") or
              (k.split(":")[0] in ("inc", "resolved") and k.split(":")[1] not in live)]:
        del cache[k]

    return {
        "updated": now.isoformat(timespec="minutes"),
        "incidents": {"days": INC_WINDOW,
                      "count": len(inc), "log": log},
        "problems": out_p,
        "changes": out_c,
        "releases": out_r,
        "solutions": out_s,
        "_titles": cache,
    }


def main():
    now = datetime.now(SCHOOL_TZ)
    incidents, problems, changes, releases, solutions = fetch()

    if "--dry-run" in sys.argv:
        print(f"resolved incidents fetched: {len(incidents)}")
        print(f"resolved problems: {sum(problem_resolved(p) for p in problems)}")
        print(f"changes: {[change_state(c, now) for c in changes]}")
        print(f"releases: {len(releases)}  solutions: {len(solutions)}")
        return

    try:
        with open(OPS_PATH) as f:
            prev = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        prev = {}

    import anthropic
    client = anthropic.Anthropic()
    data = build(client, prev.get("_titles", {}), now, incidents, problems, changes, releases, solutions)

    strip = lambda d: {k: v for k, v in d.items() if k not in ("updated", "_titles")}
    changed = strip(data) != strip(prev)
    if changed:
        os.makedirs(os.path.dirname(OPS_PATH), exist_ok=True)
        with open(OPS_PATH, "w") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write("\n")
        print("Wrote data/ops.json")
    else:
        print("No changes since last run.")

    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


if __name__ == "__main__":
    main()
