"""debox: a portable data engineering toolbox."""

from importlib.metadata import PackageNotFoundError, version
from typing import Any

from debox.session import Session, session

try:
    __version__ = version("debox")
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0"

__all__ = ["Session", "__version__", "session"]  # and debox.Datasets, made on first use


def __getattr__(name: str) -> Any:
    """`debox.Datasets`, made on first use: the dataset plugin's facade over a session of
    its own (`debox.session()`). Imported late: `import debox` stays light."""
    if name != "Datasets":
        raise AttributeError(f"module 'debox' has no attribute {name!r}")
    try:
        from debox_dataset.facade import Datasets as _Datasets
    except ModuleNotFoundError as exc:
        if exc.name != "debox_dataset":  # the plugin is there; something it imports is not
            raise
        raise AttributeError(
            "debox.Datasets needs the dataset plugin, which main gets with its `main` "
            "extra: uv sync --extra main"
        ) from None

    class Datasets(_Datasets):
        __doc__ = _Datasets.__doc__

        def open_session(self) -> Session:
            """A session of its own: `debox.session()` (DEBOX_TENANT, or the only tenant)."""
            return session()

    Datasets.__module__ = __name__
    globals()["Datasets"] = Datasets
    return Datasets


def __dir__() -> list[str]:
    return sorted({*globals(), "Datasets"})
