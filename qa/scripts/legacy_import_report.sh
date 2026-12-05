#!/usr/bin/env bash
# Hands a scenario what `flask import-legacy` reported for one of the three files QA_SEED_CMD ran it on.
#
# Usage: legacy_import_report.sh preview|applied|rerun
#
# Nothing in a browser or in the app's API can run the command, so bin/qa-seed.py runs it before the tests
# and prints what each report said as QA_SEED_LI_<FILE>_<RUN>_REPORT, _ROWS and _BLANK, next to the names
# and ids of the file's users and posts. This prints the values of one file, lower-cased and without the
# prefix, as one JSON object for the step to capture. It reads no database and calls no API.
set -euo pipefail

case "${1:-}" in
  preview|applied|rerun) ;;
  *)
    echo "usage: legacy_import_report.sh preview|applied|rerun" >&2
    exit 2
    ;;
esac

prefix="QA_SEED_LI_$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')_"
jq -n --arg prefix "$prefix" \
  'env | with_entries(select(.key | startswith($prefix)) | .key |= (ltrimstr($prefix) | ascii_downcase))'
