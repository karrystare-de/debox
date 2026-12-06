"""debox: a portable data engineering toolbox."""

from importlib.metadata import PackageNotFoundError, version

from debox.session import Session, session

try:
    __version__ = version("debox")
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0"

__all__ = ["Session", "__version__", "session"]
