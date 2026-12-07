"""Words a hint or a fix shows inside a command, quoted so the command pastes into a shell."""

from __future__ import annotations

import re
import shlex

# What a double-quoted word still expands somewhere: " $ ` \ in POSIX shells and PowerShell,
# % in cmd.exe, and ! (history in bash and zsh, delayed expansion in cmd.exe) unless `=`
# follows it, so `!=` in a package spec is safe.
_EXPANDS_IN_DOUBLE = re.compile(r'["$`\\%]|!(?!=)')


def word(value: str) -> str:
    """`value` as one shell word, quoted only when a shell would treat it specially (zsh:
    `db[oracle]` is a glob and fails with "no matches found")."""
    return value if re.fullmatch(r"[A-Za-z0-9_.-]+", value) else quoted(value)


def quoted(value: str) -> str:
    """`value` as one shell word. Double quotes when nothing in it expands there: that one
    form works in bash, zsh, cmd.exe and PowerShell. Otherwise single quotes, which cmd.exe
    does not take (nor PowerShell 5.1 around a double quote), or POSIX quoting when it holds
    a single quote too."""
    if not _EXPANDS_IN_DOUBLE.search(value):
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    return shlex.quote(value)
