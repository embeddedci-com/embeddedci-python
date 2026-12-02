"""The embeddedci-mcp package version (not the mcp library's)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("embeddedci-mcp")
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0+unknown"
