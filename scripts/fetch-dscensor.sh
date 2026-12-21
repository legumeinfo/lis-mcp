#!/usr/bin/env sh
# Clone DSCensor (not on PyPI yet) where tests/conftest.py and CI look for it:
# _deps/microservices/dscensor. Uses the ref the Dockerfile pins. Re-run to update.
set -eu
repo="${DSCENSOR_REPO:-https://github.com/legumeinfo/microservices.git}"
ref="${DSCENSOR_REF:-legumista-interop}"
dest="$(cd "$(dirname "$0")/.." && pwd)/_deps/microservices"
if [ -d "$dest/.git" ]; then
  git -C "$dest" fetch --depth 1 origin "$ref"
  git -C "$dest" checkout --quiet FETCH_HEAD
else
  mkdir -p "$(dirname "$dest")"
  git clone --depth 1 --branch "$ref" "$repo" "$dest"
fi
test -f "$dest/dscensor/dscensor/catalog.py" || { echo "ERROR: $ref has no dscensor/catalog.py" >&2; exit 1; }
echo "DSCensor at $dest/dscensor ($ref, $(git -C "$dest" rev-parse --short HEAD))"
