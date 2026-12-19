#!/usr/bin/env bash
set -euo pipefail

SOURCE=$1
MODE=$2
BRANCH=$3

paths=()
if [[ "$MODE" == status ]]; then
  paths=(data/database-status.json)
  for source in mangadot mangahub weebcentral mangadex manganato; do
    paths+=("data/$source/pipeline-progress.json")
  done
elif [[ "$MODE" == metadata ]]; then
  paths=(data/metadata data/weebcentral)
  for source in mangadot mangahub weebcentral mangadex manganato; do
    paths+=("data/$source/pipeline-progress.json")
  done
else
  paths=("data/$SOURCE")
fi

for path in "${paths[@]}"; do
  if [[ -e "$path" ]]; then git add -- "$path"; fi
done
git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
if ! git diff --cached --quiet; then
  git commit -m "Sync MangaDB $SOURCE $MODE progress [skip ci]"
fi

# Include an existing unpushed checkpoint commit from an earlier failed sync.
if git rev-parse --verify "origin/$BRANCH" >/dev/null 2>&1 &&
   git merge-base --is-ancestor HEAD "origin/$BRANCH"; then
  exit 0
fi

for attempt in 1 2 3 4 5 6; do
  if git fetch origin "$BRANCH"; then
    if git rebase FETCH_HEAD; then
      if git push origin "HEAD:refs/heads/$BRANCH"; then exit 0; fi
    else
      # Never resolve conflicts by overwriting another worker's checkpoint.
      git rebase --abort || true
    fi
  fi
  sleep $((attempt * 5))
done

echo "Unable to push $SOURCE progress after retries" >&2
exit 1
