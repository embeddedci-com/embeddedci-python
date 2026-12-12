#!/usr/bin/env bash
# Copy the sequence compiler, built as WebAssembly in benchpod-firmware (stm32h563/wasm/build/sensor_def.wasm:
# `make` in stm32h563/wasm), into the SDK. fn.check() and fn.timeline() run it offline with wasmtime, so
# they report the pod's own errors and planned times. The firmware commit it was built from and the file's
# sha256 are recorded next to it (sequences/sequence_engine.wasm.json; the SDK names the file
# sequence_engine.wasm, as the CLI does); a test checks the hash.
#
#   scripts/sync-seq-wasm.sh [path/to/benchpod-firmware]   # default: ../benchpod-firmware
#
# Run scripts/sync-seq-builtins.sh from the same checkout: the table and the WASM file come from one build.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
fw="${1:-$here/../benchpod-firmware}"
src="$fw/stm32h563/wasm/build/sensor_def.wasm"
dstdir="$here/packages/embeddedci/src/embeddedci/benchpod/sequences"
[ -f "$src" ] || { echo "sync-seq-wasm: no $src (build it: make -C $fw/stm32h563/wasm)" >&2; exit 1; }
commit="$(git -C "$fw" rev-parse HEAD)"
if [ -n "$(git -C "$fw" status --porcelain -- stm32h563/src stm32h563/wasm stm32h563/seq 2>/dev/null)" ]; then
    echo "sync-seq-wasm: warning: $fw has uncommitted changes in stm32h563/src, wasm or seq; the recorded commit is not exactly what was built" >&2
fi
cp "$src" "$dstdir/sequence_engine.wasm"
python3 - "$dstdir" "$commit" <<'PY'
import hashlib, json, os, sys
d, commit = sys.argv[1], sys.argv[2]
data = open(os.path.join(d, "sequence_engine.wasm"), "rb").read()
doc = {"file": "sequence_engine.wasm", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
       "firmware_commit": commit}
with open(os.path.join(d, "sequence_engine.wasm.json"), "w") as f:
    json.dump(doc, f, indent=2)
    f.write("\n")
print("sync-seq-wasm:", len(data), "bytes, sha256", doc["sha256"][:12], "firmware", commit[:10])
PY
