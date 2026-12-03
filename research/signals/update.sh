#!/usr/bin/env bash
# Bring the signal profiles up to date and land them on main:
#   1. copy new recordings from the receiver (collect.py's --out there)
#   2. refit (analyse.py), which rewrites results/
#   3. if results/ changed: branch, commit, push, open a PR, wait for CI, merge
#
#   PYTHON=python-with-numpy research/signals/update.sh USER@RECEIVER [DATA_DIR]
#
# DATA_DIR (default ~/rxd-signals-data) keeps every recording; nothing is
# deleted on either side. The working tree must be clean, apart from
# research/signals/excluded.txt, whose edits are committed with the results.
# Safe to run again after a failure or a power cut: it starts from main.
set -euo pipefail

host=${1:?usage: update.sh USER@RECEIVER [DATA_DIR]}
data=${2:-$HOME/rxd-signals-data}
py=${PYTHON:-python3}
here=$(cd "$(dirname "$0")" && pwd)
repo=$(git -C "$here" rev-parse --show-toplevel)
cd "$repo"

dirty=$(git status --porcelain | grep -v ' research/signals/excluded.txt$' || true)
if [ -n "$dirty" ]; then
    echo "uncommitted changes in $repo; commit or stash them first:" >&2
    echo "$dirty" >&2
    exit 1
fi
excl=research/signals/excluded.txt
keep=
if ! git diff --quiet -- "$excl"; then        # carry its edits across the pull
    keep=$(mktemp)
    cp "$excl" "$keep"
    git checkout -q -- "$excl"
fi
git switch -q main
git pull -q --ff-only
if [ -n "$keep" ]; then
    cp "$keep" "$excl"
    rm -f "$keep"
fi

mkdir -p "$data"
rsync -a --exclude '*.part' "$host:signals/data/" "$data/"
echo "$(ls "$data"/*.npz | wc -l | tr -d ' ') recordings in $data"

"$py" research/signals/analyse.py "$data" > /dev/null
if [ -z "$(git status --porcelain research/signals)" ]; then
    echo "results unchanged; nothing to commit"
    exit 0
fi

summary=$(sed -n '3p' research/signals/results/report.md)
score=$(grep -m1 '^Profiles' research/signals/results/report.md | sed 's/\*//g')
branch=signals-results-$(date -u +%Y%m%dT%H%M)
git switch -q -c "$branch"
git add research/signals
git commit -q -F - <<EOF
Signal profiles: results from $(date -u +%Y-%m-%d)

$summary
$score

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
git push -q -u origin "$branch"
url=$(gh pr create --title "Signal profiles: results from $(date -u +%Y-%m-%d)" --body "$(cat <<EOF
Refit from the recordings so far, by \`research/signals/update.sh\`. Results only: nothing installed changes.

$summary

$score

Full numbers in \`research/signals/results/report.md\`.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF
)")
echo "opened $url"

# CI takes a few seconds to register its checks; then wait for them
for _ in $(seq 30); do
    out=$(gh pr checks "$url" 2>&1 || true)
    case "$out" in
        "" | *"no checks reported"*) sleep 5 ;;
        *) break ;;
    esac
done
if ! gh pr checks "$url" --watch --fail-fast > /dev/null; then
    echo "CI failed on $url; not merged" >&2
    gh pr checks "$url" >&2 || true
    exit 1
fi
gh pr merge "$url" --merge --delete-branch > /dev/null
git switch -q main
git pull -q --ff-only
git branch -q -D "$branch" 2>/dev/null || true
echo "merged $url"
cat research/signals/results/report.md | sed -n '1,12p'
