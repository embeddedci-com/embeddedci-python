"""The sequence engine: the pod's sequence compiler built as WebAssembly, run with ``wasmtime``.

``fn.compile()`` and ``fn.plan()`` use it to compile a function and plan its times without a
pod, with the same code the pod runs. It is optional: ``pip install 'embeddedci[sequences]'``.
Calling a function on a pod never needs it.

The calling convention is the sensor engine's (benchpod-firmware ``stm32h563/wasm/``): the host
copies each input into memory from ``sd_alloc``, makes the call, reads the JSON the call wrote at
``out_ptr()`` (the call returns its length), then frees the inputs. Exports used::

    sd_alloc(n) -> ptr          sd_free(ptr)           out_ptr() -> ptr
    seq_compile(src, src_len, line_offset: i32) -> len
    seq_plan(src, src_len, args, args_len, wiring, wiring_len, opts, opts_len) -> len
    seq_simulate(src, src_len, run, run_len, world, world_len, line_offset: i32) -> len   (firmware 4.1.3 or later)

``sequence_engine.wasm`` ships in this folder (built in benchpod-firmware, the same file the sensor
engine uses; ``sequence_engine.wasm.json`` records the firmware commit and the sha256;
``scripts/sync-seq-wasm.sh`` copies both). A pod's compiler is the same C code.
"""

from __future__ import annotations

import atexit
import json
import threading
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from ..errors import BenchPodError

#: The install hint every missing-engine error carries.
INSTALL_HINT = "pip install 'embeddedci[sequences]'"
#: Run options the offline plan does not take (phase 5b: the pod's executor acts on them while it runs).
_EXECUTOR_OPTIONS = frozenset({"link_timeout_ms", "max_misses", "miss_ignore", "safe_state_on"})
#: File names tried in the package, in order.
WASM_NAMES = ("sequence_engine.wasm",)


class EngineUnavailableError(BenchPodError):
    """The sequence engine cannot be used: wasmtime is not installed, or this SDK has no WASM file."""


def _wasmtime() -> Any:
    try:
        import wasmtime  # type: ignore[import-not-found]
    except ImportError as exc:
        raise EngineUnavailableError(
            f"this needs the sequence engine, which runs on wasmtime: {INSTALL_HINT}. "
            "Calling the function on a pod does not need it.") from exc
    return wasmtime


def bundled_wasm() -> Optional[Path]:
    """The WASM file shipped with the SDK, or None when this install has none."""
    base = resources.files(__package__)
    for name in WASM_NAMES:
        ref = base.joinpath(name)
        try:
            if ref.is_file():
                return Path(str(ref))
        except OSError:
            continue
    return None


class SequenceEngine:
    """One WASM instance: ``compile`` and ``plan`` return the parsed JSON document. Calls on a
    shared instance serialize access to its store and scratch memory."""

    def __init__(self, wasm: Union[str, bytes, Path]) -> None:
        wt = _wasmtime()
        engine = wt.Engine()
        if isinstance(wasm, Path) or (isinstance(wasm, str) and not wasm.lstrip().startswith("(")):
            module = wt.Module.from_file(engine, str(wasm))
        else:                                     # WAT text or wasm bytes (tests)
            module = wt.Module(engine, wasm)
        self._lock = threading.Lock()
        self._store = wt.Store(engine)
        instance = wt.Instance(self._store, module, [])
        ex = instance.exports(self._store)
        for name in ("memory", "sd_alloc", "sd_free", "out_ptr"):
            if name not in ex:
                raise EngineUnavailableError(f"the WASM file has no export {name!r}: not a sequence engine")
        self._ex = ex
        self._mem = ex["memory"]

    def _put(self, data: bytes) -> int:
        if not data:
            return 0
        ptr = self._ex["sd_alloc"](self._store, len(data))
        if not ptr:
            raise EngineUnavailableError("the engine is out of memory")
        try:
            self._mem.write(self._store, data, ptr)
        except BaseException:
            self._ex["sd_free"](self._store, ptr)
            raise
        return int(ptr)

    def _call(self, name: str, inputs: "list[bytes]", *extra: int) -> Dict[str, Any]:
        with self._lock:
            return self._invoke(name, inputs, *extra)

    def _invoke(self, name: str, inputs: "list[bytes]", *extra: int) -> Dict[str, Any]:
        if name not in self._ex:
            raise EngineUnavailableError(f"the WASM file has no export {name!r}: it is too old for this SDK")
        ptrs = []
        try:
            for data in inputs:
                ptrs.append(self._put(data))
            argv = []
            for ptr, data in zip(ptrs, inputs):
                argv += [ptr, len(data)]
            n = int(self._ex[name](self._store, *argv, *extra))
            out = int(self._ex["out_ptr"](self._store))
            raw = bytes(self._mem.read(self._store, out, out + n))
        finally:
            for ptr in ptrs:
                if ptr:
                    self._ex["sd_free"](self._store, ptr)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise BenchPodError(f"the engine's {name} answer is not JSON ({exc})") from exc
        if not isinstance(doc, dict):
            raise BenchPodError(f"the engine's {name} answer is not a JSON object")
        return doc

    def compile(self, source: str, line_offset: int = 0) -> Dict[str, Any]:
        """``seq_compile``: ``{"ok": true, "params": [...], "steps": n}`` or a compile error
        (``ok`` false with ``line``, ``col``, ``message``, ``fix``)."""
        return self._call("seq_compile", [source.encode("utf-8")], int(line_offset))

    def plan(self, source: str, args: Optional[Mapping[str, Any]] = None,
             wiring: Optional[Mapping[str, Any]] = None,
             options: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """``seq_plan``: planned times, the step list (with each step's timing level, resource and
        effect time) and the refusals that need no live pod, among them the schedule check. ``options``
        are the run options (``trigger_out``, ``mark_steps``, ``require``, ``allow_overlap``), the
        same JSON a ``run`` takes."""
        # The run options that only act on the pod's executor (the heartbeat, max_misses, ...) change no plan.
        planned = {k: v for k, v in (options or {}).items() if k not in _EXECUTOR_OPTIONS}
        opts = json.dumps(planned).encode("utf-8") if planned else b""
        return self._call("seq_plan", [source.encode("utf-8"), json.dumps(dict(args or {})).encode("utf-8"),
                                       json.dumps(dict(wiring or {})).encode("utf-8"), opts])


    @property
    def can_simulate(self) -> bool:
        """True when this engine runs the pod's executor (``seq_simulate``): a WASM file built from firmware 4.1.3
        or later. ``fn.simulate`` falls back to the SDK's model of the executor without it."""
        return "seq_simulate" in self._ex

    def simulate(self, source: str, run: Mapping[str, Any], world: str, line_offset: int = 0) -> Dict[str, Any]:
        """``seq_simulate``: compile, prepare and run the program on the pod's own executor with a virtual clock.
        ``run`` is the run request (``args``, ``wiring``, ``timeout_s`` and the run options), ``world`` the scripted
        inputs as text (:func:`.exec_sim.world_text`). Returns ``{"ok": true, "result": {...}}`` (the result
        document of a run, done or failed), a refusal of compile or prepare (``ok`` false, ``code`` ``seq_...``) or
        ``{"ok": false, "code": "sim_missing_input" | "sim_too_long" | "sim_bad_input", ...}``."""
        return self._call("seq_simulate", [source.encode("utf-8"), json.dumps(dict(run), separators=(",", ":")).encode("utf-8"),
                                           world.encode("utf-8")], int(line_offset))


_cached: Optional[SequenceEngine] = None
_cache_lock = threading.Lock()


@atexit.register
def _release_cached_engine() -> None:
    # Drop native handles before Python tears down the wasmtime bindings.
    global _cached
    _cached = None


def load_engine(wasm: Union[str, bytes, Path, None] = None) -> SequenceEngine:
    """The shared engine (loaded on first use). ``wasm`` loads another file or WAT text and is not
    cached."""
    global _cached
    if wasm is not None:
        return SequenceEngine(wasm)
    with _cache_lock:
        if _cached is None:
            _wasmtime()                              # the install hint first
            path = bundled_wasm()
            if path is None:
                raise EngineUnavailableError(
                    "this install has no sequence engine file (sequence_engine.wasm), so compile() and "
                    "plan() are not available offline; run the function on a pod instead")
            _cached = SequenceEngine(path)
        return _cached
