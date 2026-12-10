#!/usr/bin/env bash
# Save the working-tree change since the previous checkpoint as a numbered patch.
# Never commits, never touches HEAD, branches, or the real index.
# Usage: backend/scripts/checkpoint.sh 01-lifecycle "Commit message"
set -euo pipefail
name="${1:?checkpoint name like 01-lifecycle}"; msg="${2:?commit message}"
root="$(git rev-parse --show-toplevel)"; cd "$root"
dir="backend/.local/checkpoints"; mkdir -p "$dir"; chmod 700 "$dir"
idx="$(git rev-parse --git-dir)/checkpoint-index"
rm -f "$idx"
GIT_INDEX_FILE="$idx" git read-tree HEAD
GIT_INDEX_FILE="$idx" git add -A
tree="$(GIT_INDEX_FILE="$idx" git write-tree)"
rm -f "$idx"
prev="$(cat "$dir/.last-tree" 2>/dev/null || git rev-parse 'HEAD^{tree}')"
if [ "$prev" = "$tree" ]; then echo "No changes since the last checkpoint."; exit 1; fi
git diff --binary "$prev" "$tree" > "$dir/$name.patch"
echo "$tree" > "$dir/.last-tree"
printf -- '- **%s**: %s\n' "$name" "$msg" >> "$dir/INDEX.md"
echo "Saved $dir/$name.patch"; git diff --stat "$prev" "$tree" | tail -1
