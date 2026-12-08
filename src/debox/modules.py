"""Every module the session and CLI register; it grows each phase."""

from debox.artifacts import MODULE as ARTIFACTS
from debox.notebook import MODULE as NOTEBOOK
from debox.runs import MODULE as RUNS
from debox.runtimes import MODULE as RUNTIMES
from debox.storage import MODULE as STORAGE
from debox.tenants import MODULE as TENANTS
from debox.vault import MODULE as VAULT

MODULES = (TENANTS, STORAGE, NOTEBOOK, RUNS, ARTIFACTS, VAULT, RUNTIMES)
