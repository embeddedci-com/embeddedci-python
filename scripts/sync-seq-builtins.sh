#!/usr/bin/env bash
# Copy the sequence built-in table (stm32h563/seq/builtins.json, generated in benchpod-firmware
# from stm32h563/seq/builtins.toml by tools/gen_seq_builtins.py) into the SDK. The SDK maps a
# recorded request back to the built-in that makes it (`with bp.sequence()`), so it must use
# the same table as the pod.
#
#   scripts/sync-seq-builtins.sh [path/to/benchpod-firmware]   # default: ../benchpod-firmware
#
# Until the firmware generates the file, the SDK ships a hand-written placeholder with the same
# shape ("placeholder": true); this script replaces it.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
fw="${1:-$here/../benchpod-firmware}"
src="$fw/stm32h563/seq/builtins.json"
dst="$here/packages/embeddedci/src/embeddedci/benchpod/sequences/builtins.json"
[ -f "$src" ] || { echo "sync-seq-builtins: no $src (pass the benchpod-firmware checkout; the generator is tools/gen_seq_builtins.py)" >&2; exit 1; }
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["schema"]==1 and d["builtins"]' "$src"
cp "$src" "$dst"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("sync-seq-builtins:", len(d["builtins"]), "builtins, table", str(d.get("table_hash",""))[:12])' "$dst"
