"""Keep the curated parts current: read new GitHub activity into Evidence, the AI tokens tab's "Where it stops" and the
join-key notes.

    GH_TOKEN=... python -I tools/curate.py <site dir>                     dry run: what is due, and the estimated cost
    GH_TOKEN=... python -I tools/curate.py <site dir> --show              also print the material for each
    GH_TOKEN=... ANTHROPIC_API_KEY=... python -I tools/curate.py <site dir> --write [--model M] [--effort E] [--fallback F] [--limit N]

These parts were written by an AI model from GitHub threads, and each records when it was last read against GitHub
(common.curated_units): a gap in tools/ai-gaps.json, a column's notes in <site>/column-notes.json, and each thread
<site>/evidence.json cites or has read. A part is due when one of its threads has a new comment from a person, or was closed, since
then. Evidence is also due for each feature request or feedback issue opened since it started reading them.

For a gap or a column's notes, the model gets the text as it stands, the threads it cites, and the new comments, reviews
and closures, and either leaves the text as it is or returns it with only what the activity changes. For a thread
Evidence reads, it gets the thread (all of a new issue; the new comments on one already cited) and the items already
recorded from it, and returns new items or none. Claude Haiku 5.5 (high effort) writes; a reply must pass the checks
(common.problems, and the ones below), and a text that changed, or new items, are then fact-checked against the material
by a second call (Claude Haiku 5.5, high effort). A reply that fails either gets one retry naming what failed; one that
fails twice goes to Claude Sonnet 5.5 for two more tries. A part that fails on both keeps its text and isn't marked as
read, so the next run tries it again and the daily audit flags it until then. Each part's new read_to is the time this
run read GitHub. The run is logged in <site>/update-log.json (task "curate"), with what each part changed and cost.

Evidence items get their data model parts from the names in their statement, quote and thread title (common.model_index),
and their date from the comment or description the quote is in. A changed gap is written to tools/ai-gaps.json and to
<site>/focus/ai-tokens.json, with a record for any thread it newly cites; the next refresh rebuilds the latter anyway.
"""
import datetime
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))  # python -I leaves the script's folder off the path
from common import (Spend, call_cost, curated_units, cut, escalated_item, escalated_share, escalation, estimate,  # noqa: E402
                    estimate_line, fallback_from, gh, gh_all, is_bot, log_run, model_from, model_index, norm, problems,
                    thread_activity, thread_record)

SITE, FLAGS = pathlib.Path(sys.argv[1]), sys.argv[2:]
TOOLS = pathlib.Path(__file__).parent
MODEL, SETTINGS = model_from(FLAGS, default="claude-haiku-5-5")
if "--effort" not in FLAGS:  # as the daily workflow runs it
    SETTINGS["effort"] = "high"
FALLBACK, FALLBACK_SETTINGS = fallback_from(FLAGS, MODEL)
for m, s in ((MODEL, SETTINGS), (FALLBACK, FALLBACK_SETTINGS)):
    if m:  # room for Haiku's thinking, and for a column's notes in full
        s["max_tokens"] = 16000 if m == "claude-haiku-5-5" else 4000
REVIEWER = "claude-haiku-5-5"
LIMIT = int(FLAGS[FLAGS.index("--limit") + 1]) if "--limit" in FLAGS else 30  # parts read in one run; the rest wait
MATERIAL = 40000  # characters of new activity sent for one part, the latest kept
UNTIL = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
YEAR = UNTIL[:4]
NUMBER = re.compile(r"(?<![\w&/])#(\d{2,5})\b")
PART_NAMES = {"evidence": "Evidence", "ai-gaps": "AI tokens: where it stops", "notes": "Notes on the join-key columns"}

basis = json.loads((TOOLS / "audit-basis.json").read_text())
gaps_doc = json.loads((TOOLS / "ai-gaps.json").read_text())
notes_doc = json.loads((SITE / "column-notes.json").read_text())
ev_doc = json.loads((SITE / "evidence.json").read_text())
model = json.loads((SITE / "focus" / "model.json").read_text())
_, by_word, WORDS = model_index(model)
units, ev_from, ev_read = curated_units(SITE, TOOLS, basis)

# ---- what is due ------------------------------------------------------------------------------------------------
activity, asked = thread_activity(min([u["read_to"] for u in units] + [ev_from]))
due = [dict(u, new=[n for n in u["threads"] if activity.get(n, "") > u["read_to"]]) for u in units]
due = [u for u in due if u["new"]]
watched = {u["threads"][0] for u in units if u["part"] == "evidence"}
due += [{"part": "evidence", "key": f"evidence:{n}", "label": f"#{n}", "threads": [n], "new": [n], "read_to": at, "opened": True}
        for n, at in sorted(asked) if at > ev_from and n not in watched]
due.sort(key=lambda u: (u["part"] != "ai-gaps", u["part"] != "evidence", u["key"]))  # the AI tokens tab first
left = due[LIMIT:]
due = due[:LIMIT]


def events(n, since):
    """A thread's title, state, description (whole, or the start as context) and what people did on it after since."""
    i = gh(f"issues/{n}")
    pr = bool(i.get("pull_request"))
    out = [dict(kind="comment", who=c["user"]["login"], at=c["created_at"], body=c["body"] or "")
           for c in gh_all(f"issues/{n}/comments", since=since) if not is_bot(c["user"]) and c["created_at"] > since]
    if pr:
        out += [dict(kind="inline comment", who=c["user"]["login"], at=c["created_at"], body=c["body"] or "")
                for c in gh_all(f"pulls/{n}/comments", since=since) if not is_bot(c["user"]) and c["created_at"] > since]
        out += [dict(kind=f"review ({r['state'].lower().replace('_', ' ')})", who=r["user"]["login"], at=r["submitted_at"], body=r["body"] or "")
                for r in gh_all(f"pulls/{n}/reviews") if (r.get("submitted_at") or "") > since and not is_bot(r["user"])
                and (r["body"] or r["state"] in ("APPROVED", "CHANGES_REQUESTED"))]
    merged = (i.get("pull_request") or {}).get("merged_at")
    if (merged or i["closed_at"] or "") > since:
        out.append(dict(kind="merged" if merged else f"closed ({i.get('state_reason') or 'without merging'})",
                        who=None, at=merged or i["closed_at"], body=""))
    out.sort(key=lambda e: e["at"])
    return i, pr, out


def describe(i, pr):
    state = "merged" if pr and (i.get("pull_request") or {}).get("merged_at") else i["state"]
    return f"#{i['number']} ({i['title']}): {'pull request' if pr else 'issue'}, {state}, opened by {i['user']['login']} on {i['created_at'][:10]}"


def activity_text(evs):
    """The new activity as lines the model reads, cut to MATERIAL characters, the latest kept."""
    lines = []
    for e in evs:
        if e["who"] is None:
            lines.append(f"{e['kind'].capitalize()} on {e['at'][:10]}.")
        else:
            lines.append(f"{'Comment' if e['kind'] == 'comment' else e['kind'].capitalize()} by {e['who']} on {e['at'][:10]}: {cut(e['body'], 4000) or '(no text)'}")
    while lines and sum(map(len, lines)) > MATERIAL:
        lines.pop(0)
    return lines


def text_material(u):
    """For a gap or a column's notes: the text as it stands, the threads it cites and the new activity on them."""
    if u["part"] == "ai-gaps":
        g = next(g for g in gaps_doc["gaps"] if f"gap:{g['id']}" == u["key"])
        sections = [[g["title"], g["text"]]]
        what = f"The text under the heading “{g['title']}”, in the part of the AI tokens page that says where the FOCUS specification stops for AI token billing."
    else:
        col = u["key"].split(":", 1)[1]
        sections = notes_doc["columns"][col]["sections"]
        what = f"The lab's notes on the {col} column: the debate behind it, in {len(sections)} sections."
    lines = [what, ""]
    lines += [f"Section {k} ({title}): {text}" for k, (title, text) in enumerate(sections, 1)]
    raw, people, cites = [], set(), []
    for n in u["threads"]:
        i, pr, evs = events(n, u["read_to"]) if n in u["new"] else (gh(f"issues/{n}"), None, [])
        pr = bool(i.get("pull_request"))
        cites.append(describe(i, pr))
        if evs:
            act = activity_text(evs)
            raw.append(f"\n=== {describe(i, pr)}\n" + "\n".join(act))
            people |= {e["who"] for e in evs if e["who"]} | {i["user"]["login"]}
    read = datetime.date.fromisoformat(u["read_to"][:10])
    lines += ["", "The threads it cites: " + "; ".join(cites) + ".", "",
              f"The text was last checked against GitHub on {read.day} {read:%B %Y}. What happened since then:"] + raw
    return "\n".join(lines), sections, people


def evidence_material(u):
    """For a thread Evidence reads: the thread (all of it if new, else its description's start and the new
    comments) and the items already recorded from it."""
    n = u["threads"][0]
    whole = bool(u.get("opened"))
    i, pr, evs = events(n, "1970-01-01T00:00:00Z" if whole else u["read_to"])
    body = cut(i["body"] or "", 8000 if whole else 1500)
    have = [x for x in ev_doc["items"] if n in (x.get("threads") or [])]
    lines = [describe(i, pr) + ".", "", ("The description:" if whole else "The start of the description, for context:"), body or "(none)", ""]
    lines += [("Comments:" if whole else f"New comments since {u['read_to'][:10]}:")] + (activity_text(evs) or ["(none)"])
    lines += ["", "Items already recorded from this thread:"] + ([f"- ({x['category']}) {x['statement']}" for x in have] or ["(none)"])
    sources = [(i["created_at"], body)] + [(e["at"], e["body"]) for e in evs if e["who"]]
    people = {e["who"] for e in evs if e["who"]} | {i["user"]["login"]}
    return "\n".join(lines), i, sources, people


# ---- the dry run ------------------------------------------------------------------------------------------------
work = []
for u in due:
    if u["part"] == "evidence":
        src, i, sources, people = evidence_material(u)
        work.append((u, src, {"issue": i, "sources": sources, "people": people}))
    else:
        src, sections, people = text_material(u)
        work.append((u, src, {"sections": sections, "people": people, "part": u["part"]}))
chars = [len(src) + 3000 for _, src, _ in work]  # the brief is about 3,000 characters
share = (escalated_share(SITE, MODEL, ("curate",)) or escalated_share(SITE, MODEL)) if FALLBACK else 0.0
est = estimate(chars, (MODEL, SETTINGS), (FALLBACK, FALLBACK_SETTINGS), share)
review_est = estimate(chars, (REVIEWER, {**SETTINGS, "effort": "high"}), (None, None), 0)
for k in ("input", "output", "cost"):
    est[k] = round(est[k] + review_est[k], 4) if k == "cost" else est[k] + review_est[k]
for u, src, _ in work:
    print(f"{PART_NAMES[u['part']]}: {u['label']}, new activity on {', '.join(f'#{n}' for n in u['new'])}"
          f"{' (new issue)' if u.get('opened') else ''}: {len(src):,} characters")
if left:
    print(f"{len(left)} more due, left for the next run (--limit {LIMIT}): {', '.join(u['key'] for u in left)}")
print(estimate_line(est, len(chars), share, FALLBACK).replace(" In all", f" With a fact check by {REVIEWER} for each (only a change is checked), in all")
      if work else "Nothing due: no new comments on the threads these parts cite, and no new feature requests or feedback.")
if "--show" in FLAGS:
    for u, src, _ in work:
        print(f"\n{'#' * 100}\n{u['key']}\n{src}")
if "--write" not in FLAGS:
    sys.exit()

# ---- writing ----------------------------------------------------------------------------------------------------
REVISE = """You keep a short text on a website about the FOCUS specification (FinOps Open Cost and Usage Specification) up to date. The text was written from GitHub threads in the FOCUS_Spec repository. You get the text as it stands, the threads it cites, and what happened on those threads since it was last checked: new comments, reviews, merges and closures.

Decide whether the new activity changes anything the text says, or adds something a reader of this text should know. Often it doesn't: then reply with changed false and no texts.

If it does, return every section, in the same order, with the change made:
- Change only what the new activity changes. Keep every other sentence as it is, word for word.
- Correct anything the activity shows is no longer so: a proposal that changed, a pull request merged or closed, a question decided. Add a sentence for a development that matters to what the text is about. Leave out routine activity: approvals, small wording fixes, scheduling, meeting dates.
- Keep each section about as long as it is. When adding, shorten or drop detail the new activity has made out of date.
- Cite a thread by its number (#123) where the text relies on it, using only numbers that appear in the material.
- Name organisations and groups as the material does (Task Force 1, the FinOps Foundation). PEOPLE
- Write dates as 24 November, adding the year only when it isn't the current one. Plain, matter-of-fact English: no Markdown, lists, URLs, dramatic framing or filler, and no first person.
- Say only what the material shows. Don't forecast what the group will decide."""

EVIDENCE = """You collect evidence of how the FOCUS working group finds, checks and weighs user needs, for a website about the FOCUS specification (FinOps Open Cost and Usage Specification). You get one GitHub thread from the FOCUS_Spec repository, either a new feature request or feedback issue, or new comments on a thread already used, with the items already recorded from it.

Record an item only for something that shows a user need, as one of these kinds:
- pain: a problem practitioners or tools have with FOCUS data or the specification as it stands;
- demand: who asked for something: organisations, practitioners or communities backing a request;
- use_case: what practitioners want to do with the data;
- discovery: how the group or a contributor found out about a need or a problem, such as by testing, checking providers' data or running the queries;
- tradeoff: a choice the group weighed between needs.
Corrections to the specification's wording, editorial fixes, scheduling and project management aren't evidence: return no items for them. Don't repeat an item already recorded. Most threads give one item or none, and never more than three.

For each item:
- statement: one or two sentences, at most 70 words, saying what the need is and who has it, in plain, matter-of-fact English. Name organisations as the material does. Don't name people, by GitHub username or by real name. No thread numbers, URLs or Markdown.
- quote: 3 to 15 words copied exactly from the thread's description or comments (not from the items already recorded) that show the need.
- who: the organisations the material names as having or backing the need, spelled as it does; empty if it names none.
- category: pain, demand, use_case, discovery or tradeoff."""

REVIEW = """You check text written for a website about the FOCUS specification against the material it was written from: GitHub threads from the FOCUS_Spec repository and, for an updated text, the text as it stood before.

Report only clear errors of substance that a careful reader would want fixed:
- a statement the material doesn't support or contradicts: the wrong thread, organisation or outcome, a proposal called decided, a decided question called open;
- in an updated text, a sentence of the earlier text changed or dropped although nothing in the new activity changes it, or the new activity reported wrongly;
- an evidence item that isn't evidence of a user need (a wording correction, an editorial fix), or that repeats an item already recorded;
- PEOPLE;
- a forecast of what the group will decide.

Don't report style, word choice, length or emphasis. For each finding, quote the checked text's words exactly (a short stretch) and say what is wrong. If there is nothing of this kind, return an empty list: that is the expected case."""

REVISE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["changed", "texts"], "properties": {
    "changed": {"type": "boolean"}, "texts": {"type": "array", "items": {"type": "string"}}}}
EVIDENCE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["items"], "properties": {"items": {
    "type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["category", "statement", "quote", "who"],
                               "properties": {"category": {"type": "string", "enum": ["pain", "demand", "use_case", "discovery", "tradeoff"]},
                                              "statement": {"type": "string"}, "quote": {"type": "string"},
                                              "who": {"type": "array", "items": {"type": "string"}}}}}}}
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["findings"], "properties": {
    "findings": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["quote", "problem"],
                                            "properties": {"quote": {"type": "string"}, "problem": {"type": "string"}}}}}}

import anthropic  # noqa: E402

client = anthropic.Anthropic()
spend = Spend()


def ask(model_, settings, system, messages, schema):
    r = client.messages.create(model=model_, max_tokens=settings["max_tokens"], system=system, messages=messages,
                               thinking=settings["thinking"],
                               output_config={"effort": settings["effort"], "format": {"type": "json_schema", "schema": schema}})
    spend.add(model_, r.usage)
    return r, next((b.text for b in r.content if b.type == "text"), "")


NAMING = {  # the column notes name participants by GitHub username, as they always have; the rest name no one
    "notes": ("Name a person only by their GitHub username, as the notes do, and never by a real name.",
              "a person named by a real name rather than a GitHub username"),
    "ai-gaps": ("Don't name people, by GitHub username or by real name.", "a person named, by username or real name"),
    "evidence": ("", "a person named, by username or real name"),
}


def named_people(text, people):
    return sorted(p for p in people if re.search(rf"(?<![\w-]){re.escape(p)}(?![\w-])", text, re.I))


def check_texts(data, src, ctx):
    """A gap's or notes' reply: the checks' findings, and the texts if they changed (None if not)."""
    old, part = [t for _, t in ctx["sections"]], ctx["part"]
    if not data["changed"]:
        return [], None
    texts = [t.strip() for t in data["texts"]]
    if len(texts) != len(old):
        return [f"it returned {len(texts)} sections; return all {len(old)}, in order"], None
    if texts == old:
        return [], None
    found = []
    allowed = {int(n) for n in NUMBER.findall(src)}
    for k, (t, o) in enumerate(zip(texts, old), 1):
        limit = min(max(len(o.split()) + 60, 120), 320)
        where = f"section {k}: " if len(old) > 1 else ""
        found += [where + p for p in problems(t, limit, src, thread=True)]
        if part != "notes" and (names := [x for x in named_people(t, ctx["people"]) if x not in named_people(o, ctx["people"])]):
            found.append(f"{where}it names {', '.join(names)}; name organisations and groups, not people")
        if extra := sorted({int(n) for n in NUMBER.findall(t)} - allowed):
            found.append(f"{where}it cites {', '.join(f'#{n}' for n in extra)}, which isn't in the material")
    return found, texts


def check_items(data, src, ctx):
    """Evidence items: the checks' findings, and the items."""
    found, items = [], data["items"]
    raw = norm(" ".join(b for _, b in ctx["sources"]))
    if len(items) > 3:
        found.append(f"it records {len(items)} items; record at most three")
    for k, x in enumerate(items, 1):
        found += [f"item {k}: {p}" for p in problems(x["statement"].strip(), 70, src)]
        if NUMBER.search(x["statement"]):
            found.append(f"item {k}: its statement cites a thread number; leave numbers out")
        if names := named_people(x["statement"], ctx["people"]):
            found.append(f"item {k}: it names {', '.join(names)}; name organisations, not people")
        q = x["quote"].strip().strip('"“”')
        if not 3 <= len(q.split()) <= 15:
            found.append(f"item {k}: its quote has {len(q.split())} words; quote 3 to 15")
        elif norm(q).rstrip(".") not in raw:
            found.append(f"item {k}: its quote \"{q[:60]}\" isn't in the thread's description or comments word for word")
        if missing := [w for w in x["who"] if norm(w) not in raw]:
            found.append(f"item {k}: {', '.join(missing)} isn't named in the thread; list only organisations it names")
    return found, items


def fact_check(text, src, part):
    r, reply = ask(REVIEWER, {"max_tokens": 16000, "thinking": {"type": "adaptive"}, "effort": "high"}, REVIEW.replace("PEOPLE", NAMING[part][1]),
                   [{"role": "user", "content": f"The material:\n\n{src}\n\n---\n\nThe text to check:\n\n{text}"}], REVIEW_SCHEMA)
    cost = {"model": REVIEWER, "input": r.usage.input_tokens, "output": r.usage.output_tokens, "cost": round(call_cost(REVIEWER, r.usage), 5)}
    if r.stop_reason != "end_turn":
        return [f"the fact check stopped early ({r.stop_reason})"], cost
    findings = [f for f in json.loads(reply)["findings"] if f["quote"].strip() and norm(f["quote"].strip(" .\"")) in norm(text)]
    return [f"fact check: \"{f['quote'].strip()}\": {f['problem'].strip()}" for f in findings], cost


def attempt(model_, settings, u, src, ctx, tries):
    """One model's try at a part, with one retry naming what failed. Returns (result, problems): the changed texts or
    new items, or None for no change."""
    system, schema, check = ((EVIDENCE, EVIDENCE_SCHEMA, check_items) if u["part"] == "evidence"
                             else (REVISE.replace("PEOPLE", NAMING[u["part"]][0]), REVISE_SCHEMA, check_texts))
    messages = [{"role": "user", "content": f"{src}\n\nThe current year is {YEAR}."}]
    for n in (1, 2):
        r, reply = ask(model_, settings, system, messages, schema)
        entry = {"model": model_, "try": n, "input": r.usage.input_tokens, "output": r.usage.output_tokens, "cost": round(call_cost(model_, r.usage), 5)}
        result = None
        if r.stop_reason != "end_turn":
            found = [f"the reply stopped early ({r.stop_reason})"]
        else:
            found, result = check(json.loads(reply), src, ctx)
            if not found and result:  # a change or new items: check them against the material
                shown = ("\n\n".join(f"Section {k} ({t}): {x}" for k, ((t, _), x) in enumerate(zip(ctx["sections"], result), 1))
                         if u["part"] != "evidence" else
                         "\n\n".join(f"Item {k} ({x['category']}): {x['statement']} Quote: \"{x['quote']}\" Who: {', '.join(x['who']) or 'none'}"
                                     for k, x in enumerate(result, 1)))
                found, entry["review"] = fact_check(shown, src, u["part"])
        entry["problems"] = found
        tries.append(entry)
        print(f"  {model_} try {n}: " + ("; ".join(found)[:400] if found else "no change" if not result else "passed"))
        if not found or n == 2:
            return result, found
        messages += [{"role": "assistant", "content": reply},
                     {"role": "user", "content": "That reply fails these checks: " + "; ".join(found) + ". Reply again so it passes, following the same rules."}]


def newly_cited(old, new, watched):
    """The thread numbers the new texts cite that the old ones didn't, and that aren't watched yet, in order."""
    before = {int(x) for t in old for x in NUMBER.findall(t)}
    return [n for n in dict.fromkeys(int(x) for t in new for x in NUMBER.findall(t)) if n not in before and n not in watched]


def objects_of(text):
    keys = []
    for w in WORDS.findall(text):
        if by_word[w] not in keys:
            keys.append(by_word[w])
    return keys


# ---- run ----------------------------------------------------------------------------------------------------------
parts = {p: {"read": [], "changed": [], "added": [], "failed": [], "cost": 0.0} for p in PART_NAMES}
first_pass = escalated = escalated_passed = failed = 0
escalations = []
new_threads = set()
for u, src, ctx in work:
    print(f"{u['key']}: new activity on {', '.join(f'#{n}' for n in u['new'])}")
    tries, up = [], False
    try:
        result, found = attempt(MODEL, SETTINGS, u, src, ctx, tries)
        if found and FALLBACK:
            up = True
            print(f"  escalated to {FALLBACK}")
            result, found = attempt(FALLBACK, FALLBACK_SETTINGS, u, src, ctx, tries)
    except anthropic.AuthenticationError:
        raise
    except Exception as e:  # one part's error doesn't lose the others
        result, found = None, [f"error: {type(e).__name__}: {str(e)[:200]}"]
        print(f"  {found[0]}")
        up = any(t["model"] != MODEL for t in tries)
    p = parts[u["part"]]
    p["cost"] += sum(t["cost"] + (t["review"]["cost"] if t.get("review") else 0) for t in tries)
    first_pass += not found and not up
    escalated += up
    escalated_passed += up and not found
    if up:
        item = escalated_item(u["key"], f"{PART_NAMES[u['part']]}: {u['label']}", tries, "passed" if not found else "failed")
        item["cost"] = round(item["cost"] + sum(t["review"]["cost"] for t in tries if t.get("review")), 5)
        escalations.append(item)
    if found:  # keep the text as it was, and leave the part unread so the next run tries again
        failed += 1
        p["failed"].append({"part": u["label"], "why": "error" if found[0].startswith("error:") else "checks"})
        continue
    p["read"] += u["new"]
    writer = tries[-1]["model"]
    if u["part"] == "ai-gaps":
        g = next(g for g in gaps_doc["gaps"] if f"gap:{g['id']}" == u["key"])
        if result:
            g["threads"] += newly_cited([g["text"]], result, g["threads"])
            g["text"] = result[0]
            g["written_by"] = writer
            p["changed"].append(u["label"])
        g["read_to"] = UNTIL
    elif u["part"] == "notes":
        c = notes_doc["columns"][u["key"].split(":", 1)[1]]
        if result:
            c["threads"] += newly_cited([x for _, x in c["sections"]], result, c["threads"])
            c["sections"] = [[t, x] for (t, _), x in zip(c["sections"], result)]
            c["written_by"] = writer
            p["changed"].append(u["label"])
        c["read_to"] = UNTIL
    else:
        n, i = u["threads"][0], ctx["issue"]
        k = max([int(x["id"].rsplit("-", 1)[1]) for x in ev_doc["items"] if x["id"].startswith(f"ev-{n}-")], default=0)
        for x in result or []:
            k += 1
            q = x["quote"].strip().strip('"“”')
            at = next((a for a, b in ctx["sources"] if norm(q).rstrip(".") in norm(b)), i["created_at"])
            ev_doc["items"].append({"id": f"ev-{n}-{k}", "category": x["category"], "statement": x["statement"].strip(), "quote": q,
                                    "quote_from": f"#{n}", "threads": [n], "date": at[:7], "who": x["who"],
                                    "objects": objects_of(" ".join([x["statement"], q, i["title"]])), "written_by": writer, "added": UNTIL[:10]})
            p["added"].append(f"ev-{n}-{k}")
        ev_doc["read"]["threads"][str(n)] = UNTIL

# The AI tokens tab: the changed gaps, and a record for each thread a gap now cites that it didn't.
if parts["ai-gaps"]["changed"]:
    ai_path = SITE / "focus" / "ai-tokens.json"
    ai = json.loads(ai_path.read_text())
    by_id = {g["id"]: g for g in gaps_doc["gaps"]}
    for g in ai["gaps"]:
        g["text"], g["threads"] = by_id[g["id"]]["text"], by_id[g["id"]]["threads"]
        for n in g["threads"]:
            if str(n) not in ai["threads"]:
                ai["threads"][str(n)] = thread_record(gh(f"issues/{n}"))
    ai_path.write_text(json.dumps(ai, indent=1, ensure_ascii=False))
(TOOLS / "ai-gaps.json").write_text(json.dumps(gaps_doc, indent=1, ensure_ascii=False) + "\n")
(SITE / "column-notes.json").write_text(json.dumps(notes_doc, indent=1, ensure_ascii=False))
(SITE / "evidence.json").write_text(json.dumps(ev_doc, indent=1, ensure_ascii=False))

for p in parts.values():
    p["read"] = sorted(set(p["read"]), reverse=True)
    p["cost"] = round(p["cost"], 5)
counts_ = escalation(len(work), first_pass, escalated, escalated_passed, failed)
if work:
    log_run(SITE, {"task": "curate", "model": MODEL, "effort": SETTINGS["effort"], "fallback": FALLBACK, "reviewer": REVIEWER,
                   **counts_, "left": len(left), "parts": parts, "spend": spend.report(), "cost": round(spend.cost(), 4),
                   "estimate": {k: est[k] for k in ("input", "output", "cost")}, "escalations": escalations})
print(f"Read {len(work)} parts: " + "; ".join(
    f"{PART_NAMES[k]}: {len(v['changed'])} changed, {len(v['added'])} items added, {len(v['failed'])} failed" for k, v in parts.items())
      + f". Escalated {escalated} to {FALLBACK or 'no fallback'}, {escalated_passed} passed. {spend.line()}")
