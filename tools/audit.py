"""The daily audit: one line for every part of the lab that is refreshed or checked, with what it found and what it cost.

    GH_TOKEN=... python -I tools/audit.py refresh <site dir> <FOCUS_Spec clone>     at the end of "Refresh from FOCUS_Spec"
    GH_TOKEN=... python -I tools/audit.py daily <site dir>                          at the end of "Daily discussions"
        --accept ID,ID   record what these checks see now as reviewed, in tools/audit-basis.json, and stop
        --base COMMIT    compare with this commit of the lab instead of HEAD; --at TIME: the time to record

Writes <site dir>/audit.json, newest day first, which the page's update log shows. The two workflows add to the same day,
named by its date in Brisbane. No AI calls: costs come from the entries the run added to update-log.json.

Each check has a result:
  updated   the part is rebuilt every day, and its content changed
  same      it was checked, and nothing changed
  flag      something changed that a person should look at: the lab's fixed parts (the dataset list, the joins, the sample
            data's versions, the notes and evidence) aren't changed automatically. It stays flagged every day until it is
            reviewed and accepted (--accept).
  failed    it couldn't be checked or rebuilt
"""
import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent))  # python -I leaves the script's folder off the path
from common import REPO, curated_units, thread_activity  # noqa: E402
from versions import RELEASE  # noqa: E402

RUN, SITE, ARGS = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3:]
opt = lambda name, default=None: ARGS[ARGS.index(name) + 1] if name in ARGS else default  # noqa: E731
BASE, ACCEPT = opt("--base", "HEAD"), (opt("--accept") or "").split(",") if "--accept" in ARGS else []
LAB = pathlib.Path(__file__).resolve().parent.parent
BASIS_FILE = LAB / "tools" / "audit-basis.json"
BASIS = json.loads(BASIS_FILE.read_text())
AT = opt("--at") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
when = datetime.datetime.strptime(AT, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
DAY = when.astimezone(datetime.timezone(datetime.timedelta(hours=10))).date().isoformat()
SAMPLES = f"{REPO.split('/')[0]}/FOCUS-Sample-Data"
KEEP_DAYS = 60
checks, seen = [], {}  # seen: what each flag check sees now, for --accept


def now(path):
    p = SITE / path
    return json.loads(p.read_text()) if p.exists() else None


def before(path):
    r = subprocess.run(["git", "-C", str(LAB), "show", f"{BASE}:site/{path}"], capture_output=True, text=True)
    return json.loads(r.stdout) if not r.returncode else None


def git(clone, *args):
    r = subprocess.run(["git", "-C", clone, *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[:200]}")
    return r.stdout


def api(path):
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def some(names, n=6):
    names = list(names)
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


count = lambda n, what: f"{n} {what}{'' if n == 1 else 's'}"  # noqa: E731


def check(id_, name):
    """Runs a check now. It returns (result, detail) or (result, detail, cost); an error in it is recorded as failed."""
    def run(f):
        try:
            out = f()
            if out is None:  # its step was left out of this run (one started by hand)
                return
            result, detail, *cost = out
        except Exception as e:
            result, detail, cost = "failed", f"Couldn't check: {type(e).__name__}: {str(e)[:160]}", []
        checks.append({"id": id_, "name": name, "at": AT, "run": RUN, "result": result, "detail": detail, **({"cost": round(cost[0], 5)} if cost else {})})
    return run


def without(d, *keys):
    return {k: v for k, v in (d or {}).items() if k not in keys}


def compare(old, new, what):
    """updated or same, for two {name: content} dicts."""
    added, gone = [k for k in new if k not in old], [k for k in old if k not in new]
    changed = [k for k in new if k in old and new[k] != old[k]]
    parts = [f"{len(v)} {w}: {some(v)}" for w, v in (("new", added), ("changed", changed), ("removed", gone)) if v]
    return ("updated", "; ".join(parts) + ".") if parts else ("same", f"{count(len(new), what)} checked.")


old_log = {(r["at"], r["task"]) for r in (before("update-log.json") or {"runs": []})["runs"]}
new_runs = [r for r in now("update-log.json")["runs"] if (r["at"], r["task"]) not in old_log]
OUTCOMES = {k: v.get("outcome") for k, v in json.loads(os.environ.get("STEPS") or "{}").items()}  # the workflow's steps, by id


def ai(task, step, nothing, what):
    """A part written by AI: how many texts this run wrote, and what they cost. nothing: what to say with none due."""
    runs = [r for r in new_runs if r["task"] == task]
    cost = sum(r.get("cost", 0) for r in runs)
    tried, failed = sum(r.get("attempted", 0) for r in runs), sum(r.get("failed", 0) for r in runs)
    if OUTCOMES.get(step) == "skipped":
        return None
    if OUTCOMES.get(step) == "failure":
        return "failed", "The step stopped with an error; see the GitHub run.", cost
    if not tried:
        return "same", nothing, cost
    up, best = sum(r.get("escalated", 0) for r in runs), sum(r.get("best_drafts", 0) for r in runs)
    return ("failed" if failed == tried else "updated",
            f"{count(tried - failed, what)} written" + (f", {failed} failed the checks" if failed else "") + (f", {up} passed to Sonnet" if up else "")
            + (f", {best} published as the best draft after failing the checks" if best else "") + ".", cost)


def flagged(id_, value, detail):
    """flag if what is seen now isn't what was last reviewed. detail(reviewed, now) says what changed."""
    seen[id_] = value
    was = BASIS.get(id_)
    return ("same", None) if was == value else ("flag", detail(was, value))


# ---- the refresh from FOCUS_Spec ------------------------------------------------------------------------------------
if RUN == "refresh":
    SPEC = ARGS[0]
    model, old_model = now("focus/model.json"), before("focus/model.json") or {"datasets": []}

    @check("model", "Data model: datasets and columns")
    def _():
        parts = lambda m: {**{d["name"]: without(d, "columns") for d in m["datasets"]},  # noqa: E731
                           **{f"{d['id']}.{c['id']}": c for d in m["datasets"] for c in d["columns"]}}
        return compare(parts(old_model), parts(model), "definition")

    @check("reference", "Reference: attributes, conditions and supporting material")
    def _():
        parts = lambda m: {str(x.get("id") or x.get("anchor")): x for k in ("attributes", "conditions", "topics") for x in m.get(k, [])}  # noqa: E731
        return compare(parts(old_model), parts(model), "page")

    @check("release", "FOCUS version the lab shows")
    def _():
        latest = api(f"repos/{REPO}/releases/latest")["tag_name"]
        mine, tag = model["spec"]["ref"], RELEASE["tag"]
        if git(SPEC, "rev-parse", f"{mine}:specification") != git(SPEC, "rev-parse", f"{tag}:specification"):
            return "flag", f"The lab was built from {mine}, which isn't the same as the {tag} release."
        if latest != tag:
            return "flag", f"FOCUS released {latest}; the lab still shows {tag}. README.md says how to move it."
        return "same", f"{RELEASE['version']} is the latest release, and the lab is built from it ({mine})."

    @check("next", "Coming in the next version")
    def _():
        a, b = before("focus/next.json") or {}, now("focus/next.json") or {}
        if not b or a.get("checked_at") == b["checked_at"]:
            return "failed", "The check didn't run."
        if not b["draft"]:
            return "same", "FOCUS hasn't started the next version."
        if not a:
            return "updated", f"{b['draft']['version']}: first check. {count(len(b['changes']), 'definition')} changed so far, {count(len(b['proposed']), 'open pull request')}."
        version, numbers = b["draft"]["version"], lambda d, k: {p["number"] for p in d.get(k, [])}
        parts = [f"{w}: {some(f'#{n}' for n in sorted(x, reverse=True))}" for w, x in (
            ("merged", numbers(b, "merged") - numbers(a, "merged")), ("newly proposed", numbers(b, "proposed") - numbers(a, "proposed")),
            ("no longer open", numbers(a, "proposed") - numbers(b, "proposed"))) if x]
        if a.get("changes") != b["changes"]:
            parts.insert(0, f"{count(len(b['changes']), 'definition')} now {'differs' if len(b['changes']) == 1 else 'differ'} from {b['release']}")
        told = "; ".join(parts)
        return ("updated", f"{version}: {told}.") if parts else (
            "same", f"{version}: {count(len(b['changes']), 'definition')} changed so far, {count(len(b['proposed']), 'open pull request')}.")

    @check("datasets", "List of datasets")
    def _():
        have = sorted(p.split("/")[-1] for p in git(SPEC, "ls-tree", "-d", "--name-only", "HEAD", "specification/datasets/").split())
        result, detail = flagged("datasets", have, lambda a, b: "The specification's dataset folders changed. New: "
                                 f"{some(set(b) - set(a)) or 'none'}. Gone: {some(set(a) - set(b)) or 'none'}.")
        return result, detail or f"{count(len(have), 'dataset')} in the specification, all in the lab."

    @check("joins", "Joins between datasets")
    def _():
        value = {d["name"]: hashlib.sha1(json.dumps(d["relationships_text"]).encode()).hexdigest()[:12] for d in model["datasets"]}
        for path in sorted({r["source"] for r in model["relationships"] if "/columns/" in r["source"]}):
            value[path.split("/")[-1]] = git(SPEC, "rev-parse", f"HEAD:{path}").strip()[:12]
        columns = {(d["id"], c["id"]) for d in model["datasets"] for c in d["columns"]}
        missing = sorted({f"{ds}.{c}" for r in model["relationships"] for k in r["keys"] for ds, c in ((r["a"], k[0]), (r["b"], k[1])) if (ds, c) not in columns})
        result, detail = flagged("joins", value, lambda a, b: "The specification's text on joins changed for "
                                 + some(k for k in {**a, **b} if a.get(k) != b.get(k)) + ". Check the lab's joins against it.")
        if missing:
            return "flag", f"Key columns no longer in the specification: {some(missing)}."
        return result, detail or f"{count(len(model['relationships']), 'join')}: the text they were written from is unchanged, and every key column exists."

    @check("spec-queries", "The specification's queries")
    def _():
        parts = lambda q: {x["title"]: without(x, "results", "params") for x in q or []}  # noqa: E731
        new = now("focus/spec-queries.json")
        result, detail = compare(parts(before("focus/spec-queries.json")), parts(new), "query")
        return result, detail if result == "updated" else f"{len(new)} queries checked."

    @check("quiz", "Quiz and practice queries")
    def _():
        quiz, practice = now("quiz.json"), now("practice-queries.json")
        return "same", f"{len(quiz)} quiz answers and {len(practice)} practice queries run, and all work."  # extract_sql.py stops if one doesn't

    def copy(source, latest):
        """Whether the lab's own copy of a sample (the commit in the manifest) is the latest one."""
        mine = now("focus/data/manifest.json")["sources"][source]["commit"].split("@")[1]
        return f"The lab has the latest version ({mine[:7]})." if mine == latest else f"The lab uses {mine[:7]}; the latest is {latest[:7]}."

    @check("sample-main", "Sample data: FOCUS 1.0, accepted")
    def _():
        sha = api(f"repos/{SAMPLES}/commits/main")["sha"]
        folders = sorted(f["name"] for f in api(f"repos/{SAMPLES}/contents") if f["type"] == "dir")
        result, detail = flagged("sample-main", {"commit": sha, "folders": folders}, lambda a, b: (
            f"New folders: {some(set(b['folders']) - set(a['folders']))}. " if set(b["folders"]) - set(a["folders"]) else "")
            + f"FOCUS-Sample-Data has new commits. {copy('sample', sha)}")
        return result, detail or copy("sample", sha)

    def sample_pr(n):
        def f():
            p = api(f"repos/{SAMPLES}/pulls/{n}")
            value = {"state": "merged" if p["merged_at"] else p["state"], "commit": p["head"]["sha"]}
            result, detail = flagged(f"sample-pr{n}", value, lambda a, b: " ".join(filter(None, [
                f"The pull request is now {b['state']}." if a["state"] != b["state"] else "",
                "It has new commits." if a["commit"] != b["commit"] else "", copy(f"pr{n}", b["commit"])])))
            return result, detail or f"Still {value['state']}, with no new commits. {copy(f'pr{n}', value['commit'])}"
        return f

    check("sample-pr7", "Sample data: FOCUS 1.3, proposed (PR #7)")(sample_pr(7))
    check("sample-pr5", "Sample data: FOCUS 1.4, proposed (PR #5)")(sample_pr(5))

    @check("sample-new", "Sample data: other proposals")
    def _():
        value = {str(p["number"]): p["head"]["sha"] for p in api(f"repos/{SAMPLES}/pulls?state=open&per_page=100") if p["number"] not in (5, 7)}
        result, detail = flagged("sample-new", value, lambda a, b: "Changed pull requests in FOCUS-Sample-Data: "
                                 + some(f"#{k}" + (" (new)" if k not in a else " (closed or merged)" if k not in b else " (new commits)")
                                        for k in sorted({**a, **b}, key=int) if a.get(k) != b.get(k)) + ".")
        return result, detail or f"No new ones. Not used in the lab: {some(f'#{k}' for k in sorted(value, key=int)) or 'none'}."

    @check("sample-spec", "Sample data: the specification's worked examples")
    def _():
        def parts(m):
            names = set(m["sources"]["examples"]["tables"].values())
            return {t: {**m["tables"][t], "file": hashed(m["tables"][t]["file"], m is new)} for t in names}

        def hashed(f, current):
            if current:
                return hashlib.sha1((SITE / "focus/data" / f).read_bytes()).hexdigest()
            r = subprocess.run(["git", "-C", str(LAB), "show", f"{BASE}:site/focus/data/{f}"], capture_output=True)
            return hashlib.sha1(r.stdout).hexdigest()
        new = now("focus/data/manifest.json")
        return compare(parts(before("focus/data/manifest.json")), parts(new), "table")

    @check("history", "History: pull requests and issues behind each definition")
    def _():
        a, b = (json.dumps(without(x, "spec", "status_checked"), sort_keys=True) for x in (before("focus/history.json"), now("focus/history.json")))
        return ("same", "No change.") if a == b else ("updated", "Pull requests, issues or their status changed.")

    @check("ai-tokens", "AI tokens: quotes and thread status")
    def _():
        a, b = (json.dumps(without(x, "spec", "checked"), sort_keys=True) for x in (before("focus/ai-tokens.json"), now("focus/ai-tokens.json")))
        return ("same", "No change.") if a == b else ("updated", "A quote, thread or status changed.")

    @check("summaries", "Plain-English summaries of pages and threads")
    def _():
        return ai("summaries", "summaries", "None due.", "text")

    @check("workflows", "Workflows tab")
    def _():
        if OUTCOMES.get("workflows") == "skipped":
            return None
        k = now("workflows.json").get("check") or {}
        if k == (before("workflows.json") or {}).get("check") and "--base" not in ARGS:
            return "failed", "The check didn't run.", 0
        cost = sum(r.get("cost", 0) for r in new_runs if r["task"] == "workflows")
        if k.get("missed"):
            return "failed", f"Couldn't check: {some(k['missed'])}." + (f" Updated: {some(k['updated'])}." if k["updated"] else ""), cost
        return ("updated", f"{some(k['updated'])}.", cost) if k["updated"] else ("same", "Nothing it describes has changed.", cost)


# ---- the daily discussions ------------------------------------------------------------------------------------------
if RUN == "daily":
    audit = now("audit.json") or {"days": []}

    @check("refresh-ran", "The daily refresh itself")
    def _():
        last = max((c["at"] for d in audit["days"] for c in d["checks"] if c["run"] == "refresh"), default=None)
        if last and when - datetime.datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc) < datetime.timedelta(hours=30):
            return "same", "It ran and saved its results."
        return "failed", f"No refresh has saved results since {last[:10] if last else 'the audit began'}. Look at the Refresh from FOCUS_Spec runs on GitHub."

    @check("recent", "Most recent updates")
    def _():
        return ai("recent", "recent", "No new discussion to summarise.", "thread")

    @check("daily", "Daily summary")
    def _():
        return ai("daily", "daily", "Nothing new to write.", "day")

    @check("open-requests", "Open requests on datasets and columns")
    def _():
        done = ai("open-requests", "open", "No summaries due.", "text")
        if not done:
            return None
        result, detail, cost = done
        threads = lambda d: set((d or {}).get("threads", {}))  # noqa: E731
        a, b = threads(before("open-requests.json")), threads(now("open-requests.json"))
        moved = [f"{count(len(x), 'thread')} {w}" for x, w in ((b - a, "added"), (a - b, "closed or no longer matched")) if x]
        return ("updated" if moved and result == "same" else result), " ".join([detail, *([", ".join(moved).capitalize() + "."] if moved else [])]), cost

    # The curated parts, which tools/curate.py reads new activity into earlier in the run: what it changed, and what
    # is still unread (a thread with a comment or closure after the part was last read) or failed.
    units, ev_from, _ = curated_units(SITE, LAB / "tools", BASIS)
    activity, asked, error = {}, [], None
    try:
        activity, asked = thread_activity(min([u["read_to"] for u in units] + [ev_from]))
    except Exception as e:
        error = e
    curate = [r for r in new_runs if r["task"] == "curate"]

    def curated_check(part):
        def f():
            if error:
                raise error
            seen[part] = when.date().isoformat()
            mine = [u for u in units if u["part"] == part]
            did = {k: [x for r in curate for x in r["parts"].get(part, {}).get(k, [])] for k in ("read", "changed", "added", "failed")}
            tried = {f["part"] for f in did["failed"]}  # reported below with why, so not again as unread
            unread = {n for u in mine if u["label"] not in tried for n in u["threads"] if activity.get(n, "") > u["read_to"]}
            if part == "evidence":
                watched = {u["threads"][0] for u in mine}
                unread |= {n for n, at in asked if at > ev_from and n not in watched and f"#{n}" not in tried}
            unread = sorted(unread, reverse=True)
            cost = sum(r["parts"].get(part, {}).get("cost", 0) for r in curate)
            nums = lambda ns: some((f"#{n}" for n in ns), 8)  # noqa: E731
            told = []
            if OUTCOMES.get("curate") == "failure":
                told.append("The step that reads new activity stopped with an error; see the GitHub run.")
            if did["read"]:
                what = "the new issues and comments" if part == "evidence" else "the new comments"
                done = [f"updated {some(did['changed'])}"] * bool(did["changed"]) + [f"added {count(len(did['added']), 'item')}"] * bool(did["added"])
                told.append(f"Read {what} on {nums(did['read'])}: " + (" and ".join(done) if done else "nothing to change") + ".")
            verb = "Couldn't add evidence from" if part == "evidence" else "Couldn't update"
            if checks := [f["part"] for f in did["failed"] if f["why"] == "checks"]:
                told.append(f"{verb} {some(checks)}: what was written failed the checks on both models, so "
                            + ("nothing was added" if part == "evidence" else "the text is as it was") + " and the next run tries again.")
            if errors := [f["part"] for f in did["failed"] if f["why"] == "error"]:
                told.append(f"{verb} {some(errors)}: the call to the model failed, and the next run tries again.")
            if unread:
                told.append(f"Not read yet: {nums(unread)}.")
            if told:
                return ("flag" if unread or did["failed"] or OUTCOMES.get("curate") == "failure"
                        else "updated" if did["changed"] or did["added"] else "same"), " ".join(told), cost
            last = datetime.date.fromisoformat(max(u["read_to"] for u in mine)[:10])
            return "same", f"None of the {count(len({n for u in mine for n in u['threads']}), 'thread')} it cites has had comments or closed since it was last read on {last.day} {last:%B}.", cost
        return f

    for part, name in (("notes", "Notes on the join-key columns"), ("evidence", "Evidence"), ("ai-gaps", "AI tokens: where it stops")):
        check(part, name)(curated_check(part))

if ACCEPT:
    unknown = [a for a in ACCEPT if a not in seen]
    if unknown:
        sys.exit(f"--accept: nothing to accept for {', '.join(unknown)}. This run has: {', '.join(seen)}.")
    BASIS.update({a: seen[a] for a in ACCEPT})
    BASIS_FILE.write_text(json.dumps(BASIS, indent=1) + "\n")
    print(f"Accepted: {', '.join(ACCEPT)}.")
    sys.exit()

out = now("audit.json") or {"about": "What each day's run of the lab checked, what changed and what it cost.", "days": []}
day = next((d for d in out["days"] if d["day"] == DAY), None)
if not day:
    day = {"day": DAY, "checks": []}
    out["days"].append(day)
# A second run on the same day replaces each check's line, but keeps an update the first one made and adds to its cost.
earlier = {c["id"]: c for c in day["checks"]}
for c in checks:
    was = earlier.get(c["id"], {})
    if "cost" in c:
        c["cost"] = round(c["cost"] + was.get("cost", 0), 5)
    if c["result"] == "same" and was.get("result") == "updated":
        c.update({"result": "updated", "detail": was["detail"]})
mine = {c["id"] for c in checks}
day["checks"] = [c for c in day["checks"] if c["id"] not in mine] + checks
out["days"] = sorted(out["days"], key=lambda d: d["day"], reverse=True)[:KEEP_DAYS]
(SITE / "audit.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
for c in checks:
    print(f"{c['result']:8} {c['name']}: {c['detail']}" + (f" US${c['cost']:.4f}" if c.get("cost") else ""))
