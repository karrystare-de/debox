"""Shell completion: `debox completion SHELL` prints a script that calls the hidden
`debox _complete WORDS...` (the words after `debox`, the last one being completed)."""

from __future__ import annotations

import typing

from debox.cli.render import flag
from debox.core.params import FieldInfo, describe
from debox.runtime import OperationInfo
from debox.session import NAMES

GLOBAL_VALUES = {"--tenant": "tenants", "--environment": None}  # flag -> `complete` type
GLOBAL_FLAGS = ["--json", "--tenant", "--environment", "--help", "--version"]
SHELLS = ("bash", "zsh", "powershell")

SCRIPTS = {
    "bash": """\
# debox completion for bash: add `eval "$(debox completion bash)"` to ~/.bashrc
_debox() {
    local IFS=$'\\n'
    COMPREPLY=($(debox _complete "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null))
}
complete -o default -F _debox debox
""",
    "zsh": """\
# debox completion for zsh: add `eval "$(debox completion zsh)"` to ~/.zshrc (after compinit)
_debox() {
    local -a c
    c=("${(@f)$(debox _complete "${(@)words[2,CURRENT]}" 2>/dev/null)}")
    compadd -a c
}
compdef _debox debox
""",
    "powershell": """\
# debox completion for PowerShell: add this line to your $PROFILE:
#   debox completion powershell | Out-String | Invoke-Expression
Register-ArgumentCompleter -Native -CommandName debox -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $words = @($commandAst.CommandElements | Select-Object -Skip 1 |
        ForEach-Object { $_.ToString() })
    if ($wordToComplete -eq '') { $words += '""' }
    debox _complete @words 2>$null | ForEach-Object {
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
    }
}
""",
}


def groups(ops: list[OperationInfo]) -> dict[str, dict[str, OperationInfo]]:
    out: dict[str, dict[str, OperationInfo]] = {}
    for o in ops:
        group, _, name = o.name.partition(".")
        out.setdefault(group, {})[name] = o
    return out


def is_bool(f: FieldInfo) -> bool:
    return f.type is bool or bool in typing.get_args(f.type)


def _names(kind: str | None) -> list[str]:
    source = NAMES.get(kind) if kind else None
    return source() if source else []


def values(f: FieldInfo) -> list[str]:
    return [str(c) for c in f.choices] if f.choices else _names(f.complete)


def candidates(words: list[str], ops: list[OperationInfo]) -> list[str]:
    try:
        return [c for c in _candidates(words, ops) if c.startswith(words[-1] if words else "")]
    except Exception:  # Tab must never print a traceback
        return []


def _candidates(words: list[str], ops: list[OperationInfo]) -> list[str]:
    *done, cur = words or [""]
    prev = done[-1] if done else None
    if prev in GLOBAL_VALUES:
        return _names(GLOBAL_VALUES[prev])
    rest, skip = [], False
    for w in done:
        if skip:
            skip = False
        elif w in GLOBAL_VALUES:
            skip = True
        elif w != "--json":
            rest.append(w)
    tree = groups(ops)
    if not rest:
        return [*sorted(tree), "completion", *GLOBAL_FLAGS]
    if rest[0] == "completion":
        return list(SHELLS) if len(rest) == 1 else []
    if rest[0] not in tree:
        return []
    if len(rest) == 1:
        return sorted(tree[rest[0]])
    info = tree[rest[0]].get(rest[1])
    if info is None:
        return []
    fields = describe(info.params_cls)
    takes_value = {flag(f): f for f in fields if not f.positional and not is_bool(f)}
    if prev in takes_value:
        return values(takes_value[prev])
    if cur.startswith("-"):
        flags = [flag(f) for f in fields if not f.positional]
        flags += ["--no-" + flag(f)[2:] for f in fields if not f.positional and is_bool(f)]
        return [*flags, "--json", "--tenant", "--environment", "--help"]
    used, skip = 0, False
    for w in rest[2:]:
        if skip:
            skip = False
        elif w.startswith("-"):
            skip = w in takes_value
        else:
            used += 1
    positional = [f for f in fields if f.positional]
    return values(positional[used]) if used < len(positional) else []
