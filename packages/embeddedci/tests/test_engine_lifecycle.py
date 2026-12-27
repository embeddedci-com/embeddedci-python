"""Offline regressions for the shared sequence store."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from embeddedci.benchpod.sequences.engine import SequenceEngine


def test_partial_allocation_released():
    engine = object.__new__(SequenceEngine)
    engine._lock = threading.Lock()
    engine._store = object()
    freed = []
    engine._ex = {"compile": None, "sd_free": lambda store, ptr: freed.append(ptr)}

    def put(data):
        if data == b"second":
            raise MemoryError
        return 13

    engine._put = put
    with pytest.raises(MemoryError):
        engine._call("compile", [b"first", b"second"])
    assert freed == [13]


def test_shared_calls_serialize():
    engine = object.__new__(SequenceEngine)
    engine._lock = threading.Lock()
    active = threading.Lock()

    def invoke(name, inputs):
        assert active.acquire(blocking=False)
        try:
            time.sleep(.005)
            return inputs[0]
        finally:
            active.release()

    engine._invoke = invoke
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda n: engine._call("test", [n]), range(20))) == list(range(20))
