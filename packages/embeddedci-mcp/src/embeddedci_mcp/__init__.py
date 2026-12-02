"""embeddedci-mcp — an MCP server that lets AI agents drive an EmbeddedCI BenchPod."""

from ._version import __version__
from .server import mcp
from .session import SESSION, Session

__all__ = ["mcp", "SESSION", "Session", "main", "__version__"]


def main(argv=None) -> None:
    """Console-script entry point (see ``__main__.main``)."""
    from .__main__ import main as _main

    _main(argv)
