#!/usr/bin/env bash
# Commit exactly the files ai-test-agent reported in <run-dir>/changed_files.txt (generated/healed tests,
# learned replay flows and knowledge) to a new branch and open a pull request for human review.
#
# Usage: open_pr.sh <run-dir> <base-branch> <branch-name> <title>
# Needs: git, GH_TOKEN (or GITHUB_TOKEN) with contents:write + pull-requests:write, GITHUB_REPOSITORY.
# Safety: workflow files, secrets, env files, saved browser sessions and run output are never committed.
set -euo pipefail
RUN_DIR="$1"; BASE="$2"; BRANCH="$3"; TITLE="$4"
LIST="$RUN_DIR/changed_files.txt"
if [ ! -s "$LIST" ]; then
  echo "No changed files reported - nothing to propose."
  exit 0
fi

ROOT="$(git rev-parse --show-toplevel)"
SAFE=()
while IFS= read -r file; do
  [ -z "$file" ] && continue
  rel="$(realpath --relative-to="$ROOT" "$file" 2>/dev/null || echo "$file")"
  case "$rel" in
    ../*|.github/*|*/.github/*|*.env|*.env.*|*/.ata/auth/*|*ata-results/*|*.pem|*.key|*config.properties) echo "skip (protected): $rel"; continue ;;
  esac
  [ -e "$ROOT/$rel" ] && SAFE+=("$rel")
done < "$LIST"
if [ ${#SAFE[@]} -eq 0 ]; then
  echo "No committable files after safety filtering."
  exit 0
fi

git config user.name  "${ATA_GIT_NAME:-ai-test-agent}"
git config user.email "${ATA_GIT_EMAIL:-ai-test-agent@users.noreply.github.com}"
git checkout -b "$BRANCH"
git add -- "${SAFE[@]}"
if git diff --cached --quiet; then
  echo "Nothing to commit."
  exit 0
fi
git commit -m "$TITLE" -m "Proposed by ai-test-agent. Review before merging." -m "Files: ${SAFE[*]}"
git push origin "$BRANCH"

BODY_FILE="$(mktemp)"
{
  echo "## $TITLE"
  echo
  echo "Proposed automatically by ai-test-agent - a human must review before merging."
  echo
  echo "### Files"
  for f in "${SAFE[@]}"; do echo "- \`$f\`"; done
  echo
  if [ -f "$RUN_DIR/summary.md" ]; then cat "$RUN_DIR/summary.md"; fi
  echo
  echo "### Review checklist"
  echo "- [ ] Assertions cover every expected result and none were weakened"
  echo "- [ ] No hard-coded environments, credentials or volatile ids"
  echo "- [ ] Locators follow the project's conventions"
  echo "- [ ] Learned replay flows / facts are correct and reusable"
} > "$BODY_FILE"

TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
if command -v gh >/dev/null 2>&1; then
  GH_TOKEN="$TOKEN" gh pr create --base "$BASE" --head "$BRANCH" --title "$TITLE" --body-file "$BODY_FILE"
else
  python3 - "$BASE" "$BRANCH" "$TITLE" "$BODY_FILE" <<'PY'
import json, os, sys, urllib.request
base, head, title, body_file = sys.argv[1:5]
api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
req = urllib.request.Request(f"{api}/repos/{os.environ['GITHUB_REPOSITORY']}/pulls", method="POST",
    data=json.dumps({"title": title, "head": head, "base": base, "body": open(body_file, encoding="utf-8").read()}).encode(),
    headers={"Authorization": f"Bearer {os.environ.get('GH_TOKEN') or os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
print(json.load(urllib.request.urlopen(req)).get("html_url"))
PY
fi
rm -f "$BODY_FILE"
