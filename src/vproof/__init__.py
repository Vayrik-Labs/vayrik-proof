"""vayrik-proof: test whether a coding agent's sandbox holds, using the user's own settings."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("vayrik-proof")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
