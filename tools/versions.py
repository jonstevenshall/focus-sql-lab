"""Which commits of FOCUS_Spec the lab uses: the release it shows (tools/release.json) and the draft of the next version.

    python -I tools/versions.py <FOCUS_Spec clone>     prints the commit to build the lab from

The clone needs full history, the release tags, and the branches as origin/working_draft and origin/working_draft_interim.

The release. FOCUS tags a release on a branch of its own, where the last pull requests arrive as merges that don't name
them. So the lab is built from the newest working_draft commit whose specification/ folder is identical to the tag's: the
same text, with each line's pull request in its history. If there is none, it is built from the tag.

The draft. FOCUS writes the next version on working_draft_interim while a release is being finished, and on working_draft
otherwise. The draft is whichever of the two says it is a later version than the release (specification/versions/main.md,
"Publication version 1.6"): the lower version if they differ, then the one changed most recently.
"""
import json
import pathlib
import re
import subprocess
import sys

RELEASE = json.loads((pathlib.Path(__file__).parent / "release.json").read_text())
BRANCHES = ["working_draft", "working_draft_interim"]


def git(clone, *args, ok=False, data=None):
    r = subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True, input=data)
    if r.returncode and not ok:
        raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[:200]}")
    return "" if r.returncode else r.stdout.strip()


def pin(clone):
    """The commit the lab is built from."""
    tree = git(clone, "rev-parse", f"{RELEASE['tag']}:specification")
    commits = git(clone, "rev-list", "origin/working_draft").split()
    trees = git(clone, "cat-file", "--batch-check=%(objectname)", data="".join(f"{c}:specification\n" for c in commits)).split("\n")
    return next((c for c, t in zip(commits, trees) if t == tree), None) or git(clone, "rev-parse", f"{RELEASE['tag']}^{{commit}}")


def number(version):
    return tuple(int(n) for n in version.split("."))


def draft(clone):
    """The draft of the next version: its version, branch and commit. None if neither branch has started one."""
    found = []
    for branch in BRANCHES:
        text = git(clone, "show", f"origin/{branch}:specification/versions/main.md", ok=True)
        m = re.search(r"Publication version (\d+(?:\.\d+)+)", text)
        if m and number(m.group(1)) > number(RELEASE["version"]):
            commit, when, date = git(clone, "log", "-1", "--format=%H %ct %cs", f"origin/{branch}").split()
            found.append((number(m.group(1)), -int(when), {"version": m.group(1), "branch": branch, "commit": commit, "date": date}))
    return min(found, key=lambda f: f[:2])[2] if found else None


def since(clone, release, head=None):
    """The work done since the release. heads: the draft's latest commit (or head), and the other branch's if it has moved
    past the release too. range: the same as arguments for git log, leaving out what the release has."""
    d = draft(clone)
    if not d:
        return {"draft": None, "heads": [], "range": []}
    if head:
        d["commit"] = git(clone, "rev-parse", head)
    cut = [f"^{release}", f"^{RELEASE['tag']}"]
    heads = [d["commit"]] + [c for b in BRANCHES if b != d["branch"] and (c := git(clone, "rev-parse", "-q", "--verify", f"origin/{b}", ok=True))
                             and git(clone, "rev-list", "-1", c, *cut, f"^{d['commit']}")]
    return {"draft": d, "heads": heads, "range": [*heads, *cut]}


def pull_requests(clone, revs):
    """{commit: the pull request it came in with} for a range: the one its subject ends with, or the one that merged it."""
    found = {}
    for line in git(clone, "log", "--reverse", "--format=%H\t%P\t%s", *revs).splitlines() if revs else []:
        sha, parents, subject = line.split("\t", 2)
        m = re.search(r"\(#(\d+)\)\s*$", subject) or re.match(r"Merge pull request #(\d+) ", subject)
        if m:
            found[sha] = int(m.group(1))
            if " " in parents:
                first, second = parents.split()[:2]
                for c in git(clone, "rev-list", second, f"^{first}").split():
                    found.setdefault(c, int(m.group(1)))
    return found


if __name__ == "__main__":
    print(pin(sys.argv[1]))
