"""Importing the SDK must not read the system proxy settings.

``urllib.request.build_opener`` reads them (on macOS through the SystemConfiguration framework).
A process that imports ``embeddedci`` and then forks crashes in the child when that happened
before the fork, so the redirect-safe opener in ``embeddedci._http`` is built on first use.
"""

import subprocess
import sys
import textwrap
import threading
import urllib.request

from embeddedci import _http

_PROBE = textwrap.dedent(
    """
    import urllib.request

    calls = []

    def _trap(name, real):
        def wrapper(*a, **kw):
            calls.append(name)
            return real(*a, **kw)
        return wrapper

    urllib.request.build_opener = _trap("build_opener", urllib.request.build_opener)
    urllib.request.getproxies = _trap("getproxies", urllib.request.getproxies)
    if hasattr(urllib.request, "getproxies_macosx_sysconf"):
        urllib.request.getproxies_macosx_sysconf = _trap(
            "getproxies_macosx_sysconf", urllib.request.getproxies_macosx_sysconf)

    import embeddedci
    import embeddedci._http
    import embeddedci.benchpod

    print(",".join(calls))
    """
)


def test_import_does_not_build_opener_or_read_proxies():
    out = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == "", f"called at import: {out.stdout.strip()}"


def test_opener_built_once_on_first_use(monkeypatch):
    built = []
    real = urllib.request.build_opener

    def counting(*handlers):
        built.append(handlers)
        return real(*handlers)

    monkeypatch.setattr(_http, "_opener", None)
    monkeypatch.setattr(urllib.request, "build_opener", counting)

    barrier = threading.Barrier(8)
    seen = []

    def grab():
        barrier.wait()
        seen.append(_http._get_opener())

    threads = [threading.Thread(target=grab) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(built) == 1
    assert built[0] == (_http._DropAuthOnRedirect,)
    assert all(o is seen[0] for o in seen)
    assert any(isinstance(h, _http._DropAuthOnRedirect) for h in seen[0].handlers)
