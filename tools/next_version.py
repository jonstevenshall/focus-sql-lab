"""What is coming in the next FOCUS version: what its draft has changed since the release, and the open pull requests for it.

    GH_TOKEN=... python -I tools/next_version.py <FOCUS_Spec clone> <site dir>
        --draft COMMIT   compare this commit instead of the draft branch's latest (to test a change before it is merged)

Writes <site dir>/focus/next.json, which the Data model tab's "Coming in" view shows. No AI calls. The clone is the one
refresh.yml makes: full history, the release tags and both draft branches (see versions.py, which picks the draft).

What has changed. Datasets, columns, attributes and conditions are found by what their pages say (a page with a "Column ID"
heading defines that column), not by where they are, so a renamed folder isn't a change. Each is read at three commits:
the release, the draft, and the point where the two split. The draft branch can split before the release's last
corrections, so a difference counts only if the draft differs from the split point as well as from the release.

What is proposed. The open pull requests that target the draft branch, are in the version's milestone on GitHub, or are
built on another of these (their target is its branch). Each is listed once, by what its files would change.
"""
import datetime
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile
from collections import defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).parent))  # python -I leaves the script's folder off the path
from common import gh, gh_all, graphql  # noqa: E402
from spec_text import allowed_values, clean, constraints, prose, requirements, section  # noqa: E402
from versions import BRANCHES, RELEASE, git, pin, pull_requests, since  # noqa: E402

SPEC, SITE, ARGS = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3:]
OUT = SITE / "focus" / "next.json"
WIDE = 15  # a pull request that changes more definitions than this is listed as spec-wide
NOW = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
release = pin(SPEC)
work = since(SPEC, release, ARGS[ARGS.index("--draft") + 1] if "--draft" in ARGS else None)
DRAFT, heads, PAST = work["draft"], work["heads"], work["range"]
if not DRAFT:
    OUT.write_text(json.dumps({"checked_at": NOW, "release": RELEASE["version"], "draft": None}, indent=1))
    print("Neither draft branch is a later version than the release: nothing to compare.")
    sys.exit()


# ---- the specification at a commit -------------------------------------------------------------------------------
KINDS = [("column", "Column ID"), ("attribute", "Attribute ID"), ("condition", "Operating Model Condition ID"), ("dataset", "Dataset ID")]
AREAS = [  # the rest of the repository: a pattern for its paths, and what to call it. The first four are compared page by page.
    (r"specification/appendix/", "examples"), (r"specification/metadata/", "metadata"), (r"specification/schemas/", "JSON schemas"),
    (r"specification/supported[_-]features/|specification/glossary", "supported features"),
    (r"specification/data/", "example data"), (r"supporting[_-]content/", "supporting content"),
    (r"specification/requirements[_-]model/", "requirements model"), (r"specification/", "specification build"),
    (r"guidelines/|[A-Z-]+\.md$", "project guidelines"), (r"\.github/", "GitHub automation"), (r"", "tools and settings")]
PAGES = [label for _, label in AREAS[:4]]
area = lambda path: "glossary" if "specification/glossary" in path else next(label for p, label in AREAS if re.match(p, path))  # noqa: E731
same_name = lambda path: re.sub(r"[_-]", "", path.lower())  # noqa: E731  # _ and - are ignored, so renamed folders and the links to them aren't changes


def define(text):
    """What a page defines: (kind, its ID, its parts), or None."""
    kind, heading = next(((k, h) for k, h in KINDS if re.search(rf"^## {h}\b", text, re.M)), (None, None))
    if not kind:
        return None
    c = constraints(text)
    fields = {"Name": clean(section(text, "Attribute Name" if kind == "attribute" else "Display Name")), "Description": clean(section(text, "Description")),
              **{k: c.get(k) for k in ("Column type", "Feature level", "Allows nulls", "Data type", "Value format", "Operating model conditions")},
              "Version introduced": clean(section(text, "Version Introduced"))}
    lines = lambda rows: ["  " * max(r.get("depth", 0), 0) + clean(r["md"]) for r in rows if r.get("md")]  # noqa: E731
    table = [" | ".join(clean(x) for x in row) for r in requirements(text) for row in r.get("table", [])]
    return kind, clean(section(text, heading)), {
        "fields": {k: v for k, v in fields.items() if v}, "Requirements": lines(requirements(text)) + table,
        "Allowed values": [" | ".join(r) for r in allowed_values(text)[1:]],
        "Relationships": prose(section(text, "Relationships")) if kind == "dataset" else [],
        "preview": "**Preview:**" in text, "intro": clean(text.split("\n## ", 1)[0])}


def read(commit):
    """Every definition at a commit, {key: parts}, the other pages, {name: text}, and {path: key} for both."""
    tar = subprocess.run(["git", "-C", SPEC, "archive", "--format=tar", commit, "specification"], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        files = {m.name: t.extractfile(m).read().decode("utf-8", "replace") for m in t if m.isfile() and m.name.endswith((".md", ".json"))}
    found = {p: d for p, text in files.items() if p.endswith(".md") and (d := define(text))}
    folder = {p.rsplit("/", 1)[0]: d[1] for p, d in found.items() if d[0] == "dataset"}
    items, pages, keys = {}, {}, {}
    for p, (kind, id_, parts) in found.items():
        if kind == "column":
            home = next((ds for f, ds in folder.items() if p.startswith(f + "/")), "?")
            key = f"column:{home}.{id_}"
        else:
            key = f"{kind}:{id_}"
        items[key], keys[p] = {**parts, "path": p}, key
    for p, text in files.items():
        if p not in found and (area(p) in PAGES or area(p) == "glossary"):
            title = text.split("\n", 1)[0].lstrip("# ") if p.endswith(".md") else (json.loads(text).get("title") or p.split("/")[-1])
            pages[same_name(p)] = {"text": text, "path": p, "title": clean(title)}
    return {"items": items, "pages": pages, "keys": keys, "folders": folder}


# ---- what the draft has changed ----------------------------------------------------------------------------------
pr_of = pull_requests(SPEC, PAST)


def prs(*paths):
    """The pull requests since the release that changed any of these paths, newest first."""
    commits = git(SPEC, "log", "--format=%H", "--full-history", "--no-merges", *PAST, "--", *sorted(set(paths))).split()
    return sorted({pr_of[c] for c in commits if c in pr_of}, reverse=True)


old = read(release)
changes, pages_changed, drafts = {}, {}, []
for head in heads:
    new, base = read(head), read(git(SPEC, "merge-base", head, release))
    drafts.append(new)
    for key in dict.fromkeys([*new["items"], *old["items"]]):
        n, r, b = new["items"].get(key), old["items"].get(key), base["items"].get(key)
        if key in changes or (n and r and {**n, "path": 0} == {**r, "path": 0}) or (b and n and {**b, "path": 0} == {**n, "path": 0}):
            continue
        out = {"key": key, "name": (n or r)["fields"].get("Name") or key.split(":")[1].split(".")[-1], "source": (n or r)["path"]}
        if not r:
            if b:  # removed by the release after the split: the draft hasn't caught up
                continue
            out |= {"change": "new", "description": n["fields"].get("Description", ""), "preview": n["preview"],
                    "facts": [n["fields"][k] for k in ("Feature level", "Column type", "Data type") if n["fields"].get(k)], "added": {"Requirements": n["Requirements"]}}
        elif not n:
            if not b:  # added by the release after the split
                continue
            out |= {"change": "removed"}
        else:
            b = b or r
            out |= {"change": "changed", "fields": [[k, r["fields"].get(k), n["fields"].get(k)] for k in dict.fromkeys([*r["fields"], *n["fields"]])
                                                    if n["fields"].get(k) not in (r["fields"].get(k), b["fields"].get(k))]}
            if n["preview"] != r["preview"] and n["preview"] != b["preview"]:
                out["fields"].append(["Preview", "Yes" if r["preview"] else "No", "Yes" if n["preview"] else "No"])
            lists = ("Requirements", "Allowed values", "Relationships")
            out["added"] = {k: v for k in lists if (v := [x for x in n[k] if x not in r[k] and x not in b[k]])}
            out["removed"] = {k: v for k in lists if (v := [x for x in r[k] if x in b[k] and x not in n[k]])}
            if not (out["fields"] or out["added"] or out["removed"]):
                if n["intro"] in (r["intro"], b["intro"]):
                    continue
                out["reworded"] = True  # only the explanation above the requirements
        out["prs"] = prs(*(x["path"] for x in (n, r) if x))
        changes[key] = out
    for name in dict.fromkeys([*new["pages"], *old["pages"]]):
        n, r, b = (x["pages"].get(name) for x in (new, old, base))
        text = [x and same_name(x["text"]) for x in (n, r, b)]
        if name not in pages_changed and text[0] != text[1] and text[0] != text[2]:
            pages_changed[name] = {"title": (n or r)["title"], "area": area((n or r)["path"]), "source": (n or r)["path"],
                                   "change": "changed" if n and r else "new" if n else "removed", "prs": prs(*(x["path"] for x in (n, r) if x))}
order = {"dataset": 0, "column": 0, "attribute": 1, "condition": 2}
rank = list(dict.fromkeys(k.split(":")[1].split(".")[0] for k in [*old["items"], *drafts[0]["items"]] if k.startswith("dataset:")))
changes = sorted(changes.values(), key=lambda c: (order[c["key"].split(":")[0]], (rank.index(d) if (d := c["key"].split(":")[1].split(".")[0]) in rank else 99),
                                                  not c["key"].startswith("dataset:"), c["key"]))

merged = []
for n in sorted(set(pr_of.values()), reverse=True):
    p = gh(f"pulls/{n}")
    files = [f["filename"] for f in gh_all(f"pulls/{n}/files")]
    merged.append({"number": n, "title": p["title"], "url": p["html_url"], "merged": (p["merged_at"] or "")[:10], "files": len(files),
                   "areas": sorted({area(f) for f in files})})
merged.sort(key=lambda p: (p["merged"], p["number"]), reverse=True)

# ---- what is proposed --------------------------------------------------------------------------------------------
QUERY = """pullRequests(states: OPEN, first: 50{after}) {{ totalCount pageInfo {{ hasNextPage endCursor }}
  nodes {{ number title url isDraft createdAt updatedAt changedFiles baseRefName headRefName isCrossRepository author {{ login }} milestone {{ title }}
    files(first: 100) {{ pageInfo {{ hasNextPage }} nodes {{ path changeType }} }} }} }}"""
pulls, cursor = [], None
while True:
    conn = graphql(QUERY.format(after=f', after: "{cursor}"' if cursor else ""))["pullRequests"]
    pulls += conn["nodes"]
    if not conn["pageInfo"]["hasNextPage"]:
        break
    cursor = conn["pageInfo"]["endCursor"]
if len(pulls) != conn["totalCount"]:
    sys.exit(f"GitHub listed {conn['totalCount']} open pull requests but returned {len(pulls)}: not written")

title = f"v{DRAFT['version']}"
chosen = {p["number"]: p for p in pulls if p["baseRefName"] == DRAFT["branch"] or (p["milestone"] or {}).get("title") == title}
parent = {}
while True:  # add the ones built on a chosen one, then the ones built on those
    branch = {p["headRefName"]: n for n, p in chosen.items() if not p["isCrossRepository"] and p["headRefName"] not in BRANCHES}
    parent |= {p["number"]: branch[p["baseRefName"]] for p in pulls if p["baseRefName"] in branch}
    more = {p["number"]: p for p in pulls if p["number"] in parent and p["number"] not in chosen}
    if not more:
        break
    chosen |= more

keys, folders = {}, {}
for s in (*drafts, old):
    keys, folders = {**s["keys"], **keys}, {**s["folders"], **folders}


def added_in(n):
    """The definitions a pull request adds, from the text of the pages it adds: [(key, name)]."""
    pages = {}
    for f in gh_all(f"pulls/{n}/files"):
        if f["status"] == "added" and f["filename"].endswith(".md") and f.get("patch"):
            d = define("\n".join(line[1:] for line in f["patch"].split("\n") if line.startswith("+")))
            if d and d[1]:
                pages[f["filename"]] = d
    homes = {**folders, **{p.rsplit("/", 1)[0]: d[1] for p, d in pages.items() if d[0] == "dataset"}}
    home = lambda p: next((ds for f, ds in homes.items() if p.startswith(f + "/")), "?")  # noqa: E731
    return [(f"column:{home(p)}.{d[1]}" if d[0] == "column" else f"{d[0]}:{d[1]}", d[2]["fields"].get("Name") or d[1]) for p, d in pages.items()]


def concerns(p):
    """What a pull request would add and change, the other parts of the repository it touches, and the group it belongs to."""
    files = [(f["path"], f["changeType"]) for f in p["files"]["nodes"]]
    if p["files"]["pageInfo"]["hasNextPage"]:
        files = [(f.get("previous_filename", f["filename"]), f["status"].upper()) for f in gh_all(f"pulls/{p['number']}/files")]
    changed = list(dict.fromkeys(keys[f] for f, how in files if f in keys))
    new = [f for f, how in files if how == "ADDED" and f not in keys and f.endswith(".md")
           and re.match(r"specification/(datasets|attributes|operating[_-]model[_-]conditions)/", f)]
    adds = [a for a in (added_in(p["number"]) if new else []) if a[0] not in changed]
    wide = len(changed) > WIDE
    if wide:  # an old branch can seem to add pages that have since been dropped: keep only what its title names
        adds = [a for a in adds if a[0].split(":")[1].split(".")[-1] in p["title"]]
    out = {"adds": [list(a) for a in adds], "changes": changed, "areas": sorted({area(f) for f, _ in files if f not in keys and f not in new})}
    in_model = [k.split(":")[1].split(".")[0] for k, _ in adds if k.startswith("column:")] or \
               [k.split(":")[1].split(".")[0] for k in changed if k.startswith("column:")] or \
               [k.split(":")[1] for k in changed if k.startswith("dataset:") and all(c.startswith("dataset:") for c in changed)]
    if any(k.startswith("dataset:") for k, _ in adds):
        group = "new"
    elif wide and not adds:
        group = "wide"
    elif in_model:
        group = max(dict.fromkeys(in_model), key=in_model.count)
    elif adds or changed:
        group = "rules"
    elif {*PAGES, "glossary", "example data"} & set(out["areas"]):
        group = "support"
    else:
        group = "process"
    return {**out, **({"changes": [], "definitions": len(changed)} if wide else {}), "group": group}


proposed = {}
for n, p in chosen.items():
    proposed[n] = {"number": n, "title": p["title"], "url": p["url"], "draft": p["isDraft"], "author": (p["author"] or {}).get("login"),
                   "opened": p["createdAt"][:10], "milestone": (p["milestone"] or {}).get("title"), "files": p["changedFiles"], "into": p["baseRefName"],
                   **({"on": parent[n]} if n in parent else {}), **concerns(p)}
for n, p in proposed.items():  # one that changes no definition itself goes with the one it is built on
    top = p
    while top["group"] in ("support", "process") and top.get("on") in proposed:
        top = proposed[top["on"]]
    p["group"] = top["group"]

stone = next((m for m in gh_all("milestones", state="all") if m["title"] == title), None)
names = {k.split(":")[1]: v["fields"].get("Name") for s in (old, *drafts) for k, v in s["items"].items() if k.startswith("dataset:")}
first = [d["id"] for d in json.loads((SITE / "focus" / "model.json").read_text())["datasets"]]  # the Data model's order, then any new ones
OUT.write_text(json.dumps({
    "about": "What the draft of the next FOCUS version has changed since the release, and the open pull requests for it. Built by tools/next_version.py.",
    "checked_at": NOW, "release": RELEASE["version"], "draft": DRAFT, "datasets": {d: names[d] for d in dict.fromkeys([*first, *names])},
    "milestone": stone and {"title": title, "url": stone["html_url"], "open": stone["open_issues"], "closed": stone["closed_issues"], "due": (stone["due_on"] or "")[:10]},
    "changes": changes, "pages": list(pages_changed.values()), "merged": merged,
    "proposed": sorted(proposed.values(), key=lambda p: -p["number"])}, indent=1, ensure_ascii=False))
print(f"FOCUS {DRAFT['version']} draft ({DRAFT['branch']} @ {DRAFT['commit'][:7]}) against {RELEASE['version']} ({release[:7]}): {len(changes)} definitions "
      f"changed, {len(pages_changed)} other pages, {len(merged)} pull requests merged, {len(proposed)} open.")
for c in changes:
    print(f"  {c['change']:8} {c['key']} {c['prs']}")
for g in dict.fromkeys(p["group"] for p in proposed.values()):
    print(f"  {g}: {', '.join('#' + str(n) for n, p in proposed.items() if p['group'] == g)}")
