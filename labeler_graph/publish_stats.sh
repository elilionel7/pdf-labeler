#!/bin/zsh
# Publish the stats page to Vercel with every label job so far.
#
# Run it after a label job. It rebuilds site/metrics.json from your review log
# (~/.pdf-labeler/graph-reviews.jsonl, which keeps every job), commits that one
# file so the history is backed up in git, and deploys the site folder.
# metrics.json holds counts and cost only: no names, dates of service or filenames.
set -e
cd "$(dirname "$0")"
.venv/bin/python report.py --export site/metrics.json
git add site/metrics.json
if ! git diff --cached --quiet -- site/metrics.json; then
  git commit -q -m "Update labeling stats" -- site/metrics.json
  git push -q
fi
cd site
vercel deploy --prod --yes
