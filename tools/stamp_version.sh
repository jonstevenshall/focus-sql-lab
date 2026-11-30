#!/bin/sh
# Writes site/version.json: the lab's own version, 0.<number of commits on main>, and when it was stamped. The page
# shows it in the footer as "FOCUS SQL Lab version 0.N", so it isn't read as a FOCUS release.
#
#   sh tools/stamp_version.sh          for the commit about to be made (.githooks/pre-commit runs this)
#   sh tools/stamp_version.sh --head   for the last commit, before `git commit --amend --no-edit --no-verify`
#
# The workflows use --head after `git pull --rebase`, so the number counts whatever landed on main during the run.
# After amending a commit by hand, use --head too: the hook counts an amend as a new commit. Needs full history.
set -e
cd "$(git rev-parse --show-toplevel)"
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  echo "stamp_version.sh: this is a shallow clone, so the commits can't be counted (check out with fetch-depth: 0)" >&2
  exit 1
fi
n=$(git rev-list --count HEAD 2>/dev/null || echo 0)
[ "$1" = --head ] || n=$((n + 1))
printf '{"version": "0.%s", "stamped_at": "%s"}\n' "$n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > site/version.json
git add site/version.json
