#!/usr/bin/env bash
# Prints the SHA-256 digest the app puts in a user's avatar link, as one JSON object for the step to capture.
#
# Usage: sha256_hex.sh <email>
#
# The app's avatar link is https://www.gravatar.com/avatar/<sha256 of the lower-cased email>, and jq has no
# hash function, so a scenario that creates a user with a known email asks this for the digest to compare the
# link with. It hashes only the address it is given and reads no database and calls no API.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  echo "usage: sha256_hex.sh <email>" >&2
  exit 2
fi

python3 - "$1" <<'PY'
import hashlib
import json
import sys

print(json.dumps({'digest': hashlib.sha256(sys.argv[1].lower().encode('utf-8')).hexdigest()}))
PY
