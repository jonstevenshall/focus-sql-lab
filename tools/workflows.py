"""The Workflows tab's daily check: has anything it describes changed on GitHub? If so, update only that.

    GH_TOKEN=... python -I tools/workflows.py <FOCUS_Spec clone> <site dir>              dry run: what changed, the cost
    GH_TOKEN=... ANTHROPIC_API_KEY=... python -I tools/workflows.py <clone> <site dir> --write [--model M] [--effort E]
        --redo ID,ID   also rewrite these rows, changed or not (to try a change to the brief)

Reads and writes <site dir>/workflows.json. The clone needs origin/working_draft's full history.

1. Files. Each row made from a file keeps its Git hash ("blob"). It is compared with the file now: the workflow files,
   the webhook and Slack code in the working group's vercel repository, the issue forms and CODEOWNERS.
2. Facts, which the script updates itself, with no AI: Copilot's review and pull request counts, the Requirements Model
   labels, when the dependency graph last ran, the open pull requests that change workflow files (a new one is described
   by its title), and the workflows in the working group's other repositories.
3. Only a row whose file changed, or a new workflow file, is written by an AI model (Claude Haiku 5.5, then Claude Sonnet
   5.5 if it fails twice), from the old and new file and the row's current text. It must pass the checks below (every line
   number exists, every link works) and then a fact check against the file by a second call. A row that fails keeps its
   text, still linked to the version it describes, and is marked out of date ("failed_blob"); it is tried again when the
   file next changes. With nothing changed, there are no AI calls.

"check" records when this ran, what it updated, anything it couldn't check, and the last time anything was updated.
"""
import datetime
import difflib
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent))  # python -I leaves the script's folder off the path
from common import (MODELS, REPO, Spend, call_cost, escalated_item, escalated_share, escalation, estimate,  # noqa: E402
                    estimate_line, fallback_from, graphql, log_run, model_from, norm, problems)

SPEC, SITE, FLAGS = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3:]
OUT = SITE / "workflows.json"
WRITE = "--write" in FLAGS
REDO = FLAGS[FLAGS.index("--redo") + 1].split(",") if "--redo" in FLAGS else []
MODEL, SETTINGS = model_from(FLAGS, default="claude-haiku-5-5")
FALLBACK, FALLBACK_SETTINGS = fallback_from(FLAGS, MODEL)
SETTINGS["max_tokens"] = 16000 if MODEL == "claude-haiku-5-5" else 4000  # a row is longer than a summary
if FALLBACK:
    FALLBACK_SETTINGS["max_tokens"] = 4000
REVIEWER = "claude-haiku-5-5"
ORG = REPO.split("/")[0]
DIR = ".github/workflows"
NOW = datetime.datetime.now(datetime.timezone.utc)
MONTH = lambda s: datetime.date.fromisoformat(s[:10]).strftime("%B %Y")  # noqa: E731
WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
word = lambda n: WORDS[n] if n < len(WORDS) else str(n)  # noqa: E731
LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")

data = json.loads(OUT.read_text())
groups = data["groups"]
updated, missed = [], []


def rows():
    return [x for g in groups for x in g["workflows"]]


def git(*args, ok=False):
    r = subprocess.run(["git", "-C", SPEC, *args], capture_output=True, text=True)
    if r.returncode and not ok:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout if not r.returncode else None


def api(path):
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def raw(repo, commit, path):
    with urllib.request.urlopen(f"https://raw.githubusercontent.com/{repo}/{commit}/{path}", timeout=60) as r:
        return r.read().decode()


def search(q):
    return api("search/issues?" + urllib.parse.urlencode({"q": f"repo:{REPO} is:pr {q}", "per_page": 100}))


HEAD = git("rev-parse", "origin/working_draft").strip()  # the clone is checked out at the release; workflows run from here


# ---- 1. files ---------------------------------------------------------------------------------------------------
def spec_path(x):
    """The file or folder in FOCUS_Spec a row describes, or None."""
    return None if x.get("repo") else f"{DIR}/{x['file']}" if x.get("file") else x.get("path")


def content(x, commit):
    """What a row describes, as text, at a commit: one file, or every file in a folder."""
    if x.get("repo"):
        return raw(x["repo"], commit, x["file"])
    path = spec_path(x)
    if git("cat-file", "-t", f"{commit}:{path}").strip() == "blob":
        return git("show", f"{commit}:{path}")
    names = git("ls-tree", "-r", "--name-only", commit, "--", path).split()
    return "\n".join(f"=== {n}\n{git('show', f'{commit}:{n}')}" for n in names)[:60000]


todo = []  # (row, the commit to describe, its hash there): rows for the AI model
files = {}
for line in git("ls-tree", HEAD, f"{DIR}/").splitlines():
    meta, path = line.split("\t")
    if path.endswith((".yml", ".yaml")):
        files[path.split("/")[-1]] = meta.split()[2]
# A renamed workflow keeps its row (and its address on the page). "was" holds the old name until the row is rewritten; one
# that isn't goes back to it at the end, so its links still lead to the version it describes.
for x in rows():
    if x.get("blob") and x.get("file") and not x.get("repo") and x["file"] not in files:
        moved = git("diff", "-M", "--diff-filter=R", "--name-status", x.get("commit") or data["commit"], HEAD, "--", DIR, ok=True) or ""
        new = next((m.split("\t")[2].split("/")[-1] for m in moved.splitlines() if m.split("\t")[1] == spec_path(x)), None)
        if new:
            x["was"], x["file"] = x["file"], new
for g in groups:
    for x in [x for x in g["workflows"] if x.get("blob") and x.get("file") and not x.get("repo") and x["file"] not in files]:
        g["workflows"].remove(x)
        updated.append(f"{x['name']} (removed)")
for x in rows():
    if not x.get("blob"):
        continue
    try:
        if x.get("repo"):
            now = api(f"repos/{x['repo']}/contents/{x['file']}?ref=main")["sha"]
            commit = api(f"repos/{x['repo']}/commits/main")["sha"] if now != x["blob"] or x["id"] in REDO else x["commit"]
        else:
            now, commit = (git("rev-parse", f"{HEAD}:{spec_path(x)}", ok=True) or "").strip(), HEAD
        if not now:
            missed.append(x["name"])
        elif now == x["blob"] and x["id"] not in REDO and not x.get("was"):
            x.pop("failed_blob", None)  # changed back to what the row describes
        elif now != x.get("failed_blob") or x["id"] in REDO:
            todo.append((x, commit, now))
    except Exception as e:
        print(f"Could not check {x['name']}: {type(e).__name__}: {e}")
        missed.append(x["name"])
known = {x.get("file") for x in rows() if not x.get("repo")}
tried = data.setdefault("untold", {})  # new workflow files no model could describe: file -> the hash that was tried
for f in [f for f in tried if f not in files]:
    del tried[f]
for f, blob in files.items():
    if f not in known and tried.get(f) != blob:
        todo.append(({"id": re.sub(r"\.ya?ml$", "", f), "file": f, "new": True}, HEAD, blob))


# ---- 2. facts ---------------------------------------------------------------------------------------------------
def fact(name):
    """Runs a check now. One that fails leaves the tab as it was and is listed as missed."""
    def run(check):
        try:
            check()
        except Exception as e:
            print(f"Could not check {name}: {type(e).__name__}: {e}")
            missed.append(name)
    return run


by_id = {x["id"]: x for x in rows() if x.get("id")}
group = lambda title: next(g for g in groups if g["title"] == title)  # noqa: E731


def put(x, key, value, name):
    if x.get(key) != value:
        x[key] = value
        if name not in updated:
            updated.append(name)


@fact("GitHub Copilot")
def copilot():
    x, at = by_id["copilot"], []
    pulls = f"https://github.com/{REPO}/pull/"
    for pr in search("reviewed-by:copilot-pull-request-reviewer[bot]")["items"]:
        for r in api(f"repos/{REPO}/pulls/{pr['number']}/reviews?per_page=100"):
            if r["user"] and "copilot" in r["user"]["login"].lower():
                at.append((r["submitted_at"], pr["number"], not re.search(r"(?:un|wasn['’]t )able to review", r["body"] or "")))
    if not at:
        raise RuntimeError("no Copilot reviews found")
    at.sort()
    done = [a for a in at if a[2]]
    put(next(i for i in x["list"] if i["if"] == "Code review"), "t",
        f"comments on a pull request when someone asks it to, and never approves or blocks one. Asked {len(at)} times from "
        f"{MONTH(at[0][0])} to {MONTH(at[-1][0])}, it did {len(done)} reviews. The others hit a quota or size limit. Its latest "
        f"review is on [#{done[-1][1]}]({pulls}{done[-1][1]}). ([Runs](https://github.com/{REPO}/actions/workflows/agents/copilot-pull-request-reviewer))",
        x["name"])
    own = sorted(search("author:app/copilot-swe-agent")["items"], key=lambda p: p["number"])
    merged = sum(bool(p["pull_request"].get("merged_at")) for p in own)
    put(next(i for i in x["list"] if i["if"] == "Cloud agent"), "t",
        f"writes code in a pull request. It has opened {word(len(own))}, {'none' if not merged else word(merged)} of them merged (latest: "
        + ", ".join(f"[#{p['number']}]({pulls}{p['number']})" for p in own[-3:])
        + f"). ([Runs](https://github.com/{REPO}/actions/workflows/copilot-swe-agent/copilot))", x["name"])


@fact("Requirements Model labels")
def labels():
    x = by_id.get("rm_extraction")
    if x:
        n = {name: search(f'label:"{name}"')["total_count"] for name in ("RM extracted", "RM curated", "RM match")}
        put(x, "fact", "No pull request has any of the three labels yet." if not any(n.values())
            else "Pull requests with each label: " + ", ".join(f"{k} {v}" for k, v in n.items()) + ".", x["name"])


@fact("Dependency graph")
def graph():
    flows = api(f"repos/{REPO}/actions/workflows?per_page=100")["workflows"]
    flow = next(f for f in flows if f["path"] == "dynamic/dependabot/update-graph")
    last = api(f"repos/{REPO}/actions/workflows/{flow['id']}/runs?per_page=1")["workflow_runs"][0]["created_at"]
    put(by_id["dependency-graph"], "does", f"Lists the Python packages in the requirements files. Last ran in {MONTH(last)}.", "Dependency graph")


def title(s):
    """A pull request's title without the repository's prefixes, and safe to put in the tab's text."""
    s = re.sub(r"^\s*\[[A-Za-z ]+\]\s*", "", s)
    return re.sub(r"^[A-Za-z]+ #\d+(?:-\w+)?:?\s*", "", s).translate(str.maketrans("[]", "()", "`")).strip().rstrip(".")


@fact("Open pull requests")
def proposed():
    g, now, after = group("Proposed in open pull requests"), {}, ""
    while True:
        page = graphql(f"pullRequests(states: OPEN, first: 50{after}) {{ pageInfo {{ hasNextPage endCursor }} "
                       "nodes { number title files(first: 100) { nodes { path } } } }")["pullRequests"]
        for p in page["nodes"]:
            changed = sorted(f["path"].split("/")[-1] for f in (p["files"] or {"nodes": []})["nodes"] if f["path"].startswith(DIR + "/"))
            if changed:
                now[p["number"]] = (p["title"], changed)
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = f', after: "{page["pageInfo"]["endCursor"]}"'
    have = {int(x["name"][1:]): x for x in g["workflows"]}
    for n in [n for n in have if n not in now]:
        g["workflows"].remove(have[n])
        updated.append(f"#{n} (no longer open)")
    for n, (t, changed) in sorted(now.items()):
        x = have.get(n)
        if x and x.setdefault("files", changed) == changed:
            continue
        if not x:
            x = {"name": f"#{n}", "u": f"https://github.com/{REPO}/pull/{n}"}
            g["workflows"].append(x)
        x.update({"does": f"{title(t)}. Changes {', '.join(f'`{f}`' for f in changed)}.", "files": changed})
        updated.append(f"#{n}")


@fact("Other repositories")
def others():
    g = group("The working group's other repositories")
    have = {x["name"]: x for x in g["workflows"]}
    for r in api(f"orgs/{ORG}/repos?per_page=100&type=public"):
        if r["archived"] or r["full_name"] == REPO:
            continue
        runs = sorted(f["name"] for f in api(f"repos/{r['full_name']}/actions/workflows?per_page=100")["workflows"]
                      if f["state"] == "active" and not re.match(r"dynamic/(?!pages)", f["path"]))
        x = have.pop(r["name"], None)
        if x and x.setdefault("seen", runs) == runs or not x and not runs:
            continue
        if not runs:
            g["workflows"].remove(x)
        elif x:
            x.update({"does": f"Runs {', '.join(runs)}.", "seen": runs})
        else:
            g["workflows"].append({"name": r["name"], "u": f"https://github.com/{r['full_name']}/actions", "does": f"Runs {', '.join(runs)}.", "seen": runs})
        updated.append(r["name"])
    for x in have.values():  # archived, renamed or no longer public
        g["workflows"].remove(x)
        updated.append(f"{x['name']} (removed)")


# ---- 3. rows written by an AI model ---------------------------------------------------------------------------------
RULES = """You keep a page that explains, in plain English, what the GitHub Actions workflows and related files of the FOCUS specification repository do. Each workflow has a row: one sentence on what it does, when it runs, and its steps with their branches. Every line links to the lines of the file it describes. The reader follows the FOCUS working group and may not read code.

You are given a file with numbered lines. When the file has changed, you also get the row as it is now and what changed. Write the row for the file as it is now:
- Keep the current wording wherever it is still right. Change only what the new version makes wrong or leaves out, and correct every line number.
- "does": one plain sentence of at most 18 words, with no links or code, ending in a full stop.
- "when": one entry for each thing that starts the workflow or limits when it runs. No full stop at the end.
- "steps": what it does, in order, as short instructions ("Count the pull request's unresolved threads."). Leave out checkouts, lookups, echo lines and waits that don't change the outcome.
- "branches": the if/otherwise cases of a step. "if" is the condition ("Not there", "Otherwise") with no colon; "t" is what happens, as a short phrase that reads on from it and ends in a full stop.
- "first" and "last": the lines of the file that show it. Use 0 and 0 when a step's branches carry the lines.
- "note": something a reader needs that isn't a step, or an empty string.
- Name things as the repository does (field names, label names, branch names). Put file names, folders, branches and event names in `backticks`.
- Link a file, folder or script the workflow uses as [words](path/from/the/repository/root), with / at the end of a folder. Link another row as [its name](#workflows/its-id). Use only paths you can see in the file or in the current row.
- Say only what the file shows. Don't judge it, guess why it was written or describe earlier versions. Plain words: no jargon the file doesn't use, no he or she."""

REVIEW = """You check a plain-English description of a file against the file itself, whose lines are numbered. Report only clear errors of substance that a careful reader would want fixed: something the file doesn't do, a wrong condition, trigger, name or number, a line reference that doesn't show what it is given for, or a trigger or outcome that matters and is missing. Don't report style, word choice, level of detail, steps left out because they are lookups, checkouts or logging, or general facts about GitHub. For each finding, quote the description's words exactly (a short stretch) and say what is wrong. If there is nothing of this kind, return an empty list: that is the expected case."""


def obj(**props):
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


S, N = {"type": "string"}, {"type": "integer"}
many = lambda item: {"type": "array", "items": item}  # noqa: E731
BRANCH = obj(**{"if": S, "t": S, "first": N, "last": N})
ROW = dict(does=S, when=many(obj(t=S, first=N, last=N)), steps=many(obj(t=S, first=N, last=N, branches=many(BRANCH))), note=S)
REVIEW_SCHEMA = obj(findings=many(obj(quote=S, problem=S)))
MAIN = [g["title"] for g in groups[:3]]


def line_item(i):
    out = {"if": i["if"].strip().rstrip(":")} if i.get("if") else {}
    out["t"] = i["t"].strip()
    if i["first"] or i["last"]:
        out["l"] = [i["first"], i["last"]]
    if i.get("branches"):
        out["b"] = [line_item(b) for b in i["branches"]]
    return out


def all_items(x):
    return [p for q in [*x.get("when", []), *x.get("steps", [])] for p in [q, *q.get("b", [])]]


allowed = {u for _, u in LINK.findall(json.dumps(data, ensure_ascii=False)) if u.startswith("https:")}


def bad_link(u, commit):
    if u.startswith("#workflows/"):
        return u[11:] not in {x["id"] for x in rows() if x.get("id")}
    if u.startswith("#"):
        return u != "#recent"
    if u.startswith("https:"):
        if u in allowed:
            return False
        if not u.startswith(f"https://github.com/{ORG}/"):
            return True
        try:
            urllib.request.urlopen(u, timeout=30).close()
            return False
        except Exception:
            return True
    kind = (git("cat-file", "-t", f"{commit}:{u.split('#')[0].rstrip('/')}", ok=True) or "").strip()
    return kind != ("tree" if u.endswith("/") else "blob")


def row_problems(x, text, commit, plain_row):
    """What's wrong with a row the model wrote: an empty list if it passes. commit is the one its links lead to."""
    found, n = [], len(text.splitlines())
    if "`" in x["does"] or LINK.search(x["does"]) or not x["does"].endswith(".") or len(x["does"].split()) > (40 if plain_row else 20):
        found.append('"does" must be one plain sentence of at most 18 words, with no links or code, ending in a full stop')
    if not plain_row and not (x["when"] and x["steps"]):
        found.append('"when" and "steps" each need at least one entry')
    for i in all_items(x):
        where = f'"{i["t"][:50]}"'
        if i.get("l") and not 1 <= i["l"][0] <= i["l"][1] <= n:
            found.append(f"{where} gives lines {i['l'][0]} to {i['l'][1]}; the file has {n} lines")
        if not i.get("l") and not i.get("b") and i.get("if") != "Otherwise":
            found.append(f"{where} has no line numbers")
    for t in [x["does"], x.get("note", ""), *(s for i in all_items(x) for s in (i["t"], i.get("if", "")))]:
        if not t:
            continue
        for label, u in LINK.findall(t):
            if bad_link(u, commit):
                found.append(f"the link [{label}]({u}) doesn't lead anywhere; use a path that exists, or plain words")
        found += [f"in \"{t[:50]}\": {p}" for p in problems(re.sub(r"`([^`]+)`", r"\1", LINK.sub(r"\1", t)).lstrip("#- "), 70, text)]
    return found


def readable(x):
    """The row as the fact check reads it."""
    def show(i, pad):
        at = f" (lines {i['l'][0]} to {i['l'][1]})" if i.get("l") else ""
        return [f"{pad}- {i['if'] + ': ' if i.get('if') else ''}{i['t']}{at}", *(s for b in i.get("b", []) for s in show(b, pad + "  "))]
    out = [x["does"], "Runs when:", *(s for i in x.get("when", []) for s in show(i, "")), "Steps:", *(s for i in x.get("steps", []) for s in show(i, ""))]
    return LINK.sub(r"\1", "\n".join(out + [x.get("note", "")])).replace("`", "")


def brief(x, commit):
    """The file a row describes, the same with its lines numbered, and all the model is sent for it."""
    text = content(x, commit)
    parts = [f"The file: {x.get('repo', REPO)}, {x['file'] if x.get('repo') else spec_path({**x, 'blob': 1})}\n\n"
             + "\n".join(f"{n}: {line}" for n, line in enumerate(text.splitlines(), 1))]
    if x.get("new"):
        like = next(r for r in rows() if r.get("steps") and r.get("blob"))
        parts.append("This workflow is new, so it has no row yet. Choose the group it belongs to. A row for another workflow, as an "
                     "example of the style (\"l\" is its first and last line, \"b\" its branches):\n" + json.dumps(like, ensure_ascii=False))
    else:
        old_at = x.get("commit") or data["commit"]
        old = content({**x, "file": x.get("was", x["file"])} if x.get("file") else x, old_at)
        diff = "\n".join(difflib.unified_diff(old.splitlines(), text.splitlines(), "before", "now", lineterm="", n=2))
        shown = {k: x[k] for k in ("name", "does", "when", "steps", "note") if k in x}
        parts += ["The row as it is now (\"l\" is the first and last line, \"b\" the branches):\n" + json.dumps(shown, ensure_ascii=False),
                  "What changed in the file:\n" + (diff or "Nothing: write the row again.")]
        if not x.get("steps"):
            parts.append('This row has only a "does" of up to 35 words. Leave "when" and "steps" empty and "note" an empty string.')
    parts.append("The other rows you can link to: " + ", ".join(f"{r['name']} (#workflows/{r['id']})" for r in rows() if r.get("id") and r is not x))
    return text, parts[0], "\n\n".join(parts)


work = []
for x, commit, blob in todo:
    try:
        work.append((x, commit, blob, *brief(x, commit)))
    except Exception as e:
        print(f"Could not read {x.get('name', x['file'])}: {type(e).__name__}: {e}")
        missed.append(x.get("name", x.get("file")))
name_of = lambda x: x.get("name") or x["file"]  # noqa: E731
print("Files changed: " + (", ".join(name_of(w[0]) for w in work) or "none") + ". Facts updated: " + (", ".join(updated) or "none")
      + ". Not checked: " + (", ".join(missed) or "none") + ".")
est = None
if work:
    share = escalated_share(SITE, MODEL, ("workflows",)) if FALLBACK else 0.0
    chars = [2 * (len(RULES) + len(w[5])) for w in work]  # twice: the fact check reads the file again
    est = estimate(chars, (MODEL, SETTINGS), (FALLBACK, FALLBACK_SETTINGS), share)
    print(estimate_line(est, len(work), share, FALLBACK))
if not WRITE:
    sys.exit()

spend, counts, escalations = Spend(), {"first": 0, "up": 0, "up_passed": 0, "failed": 0}, []


def ask(client, model, settings, system, messages, schema):
    r = client.messages.create(model=model, max_tokens=settings["max_tokens"], system=system, messages=messages, thinking=settings["thinking"],
                               output_config={"effort": settings["effort"], "format": {"type": "json_schema", "schema": schema}})
    spend.add(model, r.usage)
    used = {"model": model, "input": r.usage.input_tokens, "output": r.usage.output_tokens, "cost": round(call_cost(model, r.usage), 5)}
    text = "".join(b.text for b in r.content if b.type == "text")
    return (json.loads(text) if r.stop_reason == "end_turn" else None), text, r.stop_reason, used


def write_row(client, x, commit, text, numbered, sent, tries):
    """(the new row's parts, what is still wrong) from the first model, then the fallback, with two tries each."""
    schema = obj(**ROW, name=S, group={"type": "string", "enum": MAIN}) if x.get("new") else obj(**ROW)
    plain_row = not x.get("new") and not x.get("steps")
    made, found = None, ["not tried"]
    for model, settings in [(MODEL, SETTINGS)] + ([(FALLBACK, FALLBACK_SETTINGS)] if FALLBACK else []):
        messages = [{"role": "user", "content": sent}]
        for n in (1, 2):
            reply, said, stop, used = ask(client, model, settings, RULES, messages, schema)
            entry = {**used, "try": n}
            if reply is None:
                found = [f"the reply stopped early ({stop})"]
            else:
                made = {"does": reply["does"].strip(), "note": reply["note"].strip(),
                        **({} if plain_row else {"when": [line_item(i) for i in reply["when"]], "steps": [line_item(i) for i in reply["steps"]]})}
                if x.get("new"):
                    made.update({"name": reply["name"].strip(), "group": reply["group"]})
                found = row_problems(made, text, data["commit"] if x.get("repo") else commit, plain_row)
                if not found:
                    shown = readable(made)
                    review, _, stop, entry["review"] = ask(client, REVIEWER, {**MODELS[REVIEWER], "effort": "high", "max_tokens": 16000}, REVIEW, [
                        {"role": "user", "content": f"{numbered}\n\n---\n\nThe description:\n\n{shown}"}], REVIEW_SCHEMA)
                    found = [f"the fact check stopped early ({stop})"] if review is None else [
                        f"fact check: \"{f['quote']}\": {f['problem']}" for f in review["findings"]
                        if f["quote"].strip() and norm(f["quote"].strip(' ."')) in norm(shown)]
            entry["problems"] = found
            tries.append(entry)
            print(f"  {model} try {n}: " + ("passed" if not found else "; ".join(found)[:600]))
            if not found:
                return made, found
            messages += [{"role": "assistant", "content": said or "(no reply)"},
                         {"role": "user", "content": "That row fails these checks: " + "; ".join(found) + ". Write it again so it passes, following the same rules."}]
    return made, found


client = None
if work:
    try:
        import anthropic  # noqa: E402

        client = anthropic.Anthropic()
    except Exception as e:  # no key or no package: the facts are still saved, and the next run tries the rows again
        print(f"No AI model: {type(e).__name__}: {str(e)[:200]}")
        missed += [name_of(w[0]) for w in work]
if client:
    for x, commit, blob, text, numbered, sent in work:
        print(f"{name_of(x)}:")
        tries = []
        try:
            made, found = write_row(client, x, commit, text, numbered, sent, tries)
        except Exception as e:  # an API or network error: the row stays as it is, and the next run tries again
            print(f"  {type(e).__name__}: {str(e)[:300]}")
            missed.append(name_of(x))
            counts["failed"] += 1
            continue
        up = any(t["model"] != MODEL for t in tries)
        counts["up"] += up
        counts["up_passed"] += up and not found
        counts["first"] += not up and not found
        counts["failed"] += bool(found)
        if up:
            item = escalated_item(x["id"], name_of(x), tries, "failed" if found else "passed")
            item["cost"] = round(item["cost"] + sum(t["review"]["cost"] for t in tries if t.get("review")), 5)
            escalations.append(item)
        if found:
            if x.get("new"):
                tried[x["file"]] = blob
            else:
                x["failed_blob"] = blob
            continue
        if x.pop("new", None):
            target = group(made.pop("group"))
            x = {"id": x["id"], "file": x["file"], "blob": blob, "name": made.pop("name"), **made}
            target["workflows"].append(x)
        x.update({**made, "blob": blob, "commit": commit, "read_on": NOW.date().isoformat()})
        for k in ("failed_blob", "was"):
            x.pop(k, None)
        if not x["note"]:
            del x["note"]
        updated.append(x["name"])

for x in rows():
    if x.get("was"):
        x["file"] = x.pop("was")
# A link to a row that has gone becomes plain words, and the introduction counts the rows there are.
ids = {x["id"] for x in rows() if x.get("id")}
data = json.loads(LINK.sub(lambda m: m.group(0) if not m.group(2).startswith("#workflows/") or m.group(2)[11:] in ids else m.group(1),
                           json.dumps(data, ensure_ascii=False)))
a, b, c = (len(g["workflows"]) for g in data["groups"][:3])
data["about"] = (f"FOCUS_Spec runs {a + b + c} GitHub Actions workflows: {word(a)} for its [project board](https://github.com/orgs/{ORG}/projects/5) and "
                 f"issue threads, {word(b)} to check pull requests, and {word(c)} to build the specification. Other automation, such as Copilot, the "
                 "CLA check and a Slack post, runs outside those files.")
at = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
last = {"at": at, "what": updated} if updated else (data.get("check") or {}).get("last_update")
data["check"] = {"at": at, "updated": updated, "missed": missed, "last_update": last}


def fmt(o, d=0):
    """JSON with one line for anything that holds no list of objects, so the file stays easy to read and edit by hand."""
    nested = any(isinstance(v, list) and v and isinstance(v[0], dict) for v in o.values()) if isinstance(o, dict) else isinstance(o, list) and o and isinstance(o[0], dict)
    if not nested:
        return json.dumps(o, ensure_ascii=False)
    pad, end = " " * (d + 1), " " * d
    if isinstance(o, dict):
        return "{\n" + ",\n".join(f"{pad}{json.dumps(k)}: {fmt(v, d + 1)}" for k, v in o.items()) + f"\n{end}}}"
    return "[\n" + ",\n".join(pad + fmt(v, d + 1) for v in o) + f"\n{end}]"


OUT.write_text(fmt(data) + "\n")
if client:
    log_run(SITE, {"task": "workflows", "model": MODEL, "effort": SETTINGS["effort"], "fallback": FALLBACK, "reviewer": REVIEWER,
                   **escalation(len(work), counts["first"], counts["up"], counts["up_passed"], counts["failed"]),
                   "spend": spend.report(), "cost": round(spend.cost(), 4),
                   "estimate": {k: est[k] for k in ("input", "output", "cost")}, "escalations": escalations})
print(f"Wrote {OUT}. Updated: {', '.join(updated) or 'nothing'}. {len(work)} rows for the AI model, {counts['failed']} failed. {spend.line()}")
