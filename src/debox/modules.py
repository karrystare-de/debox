"""Every module the session and CLI register; it grows each phase."""

from debox.storage import MODULE as STORAGE
from debox.tenants import MODULE as TENANTS

MODULES = (TENANTS, STORAGE)
