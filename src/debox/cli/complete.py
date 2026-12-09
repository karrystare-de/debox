"""Shell completion: `debox completion SHELL` prints a script that calls the hidden
`debox _complete WORDS...` (the words after `debox`, the last one being completed)."""

from __future__ import annotations

import typing

from debox.cli.render import GLOBAL_FLAGS, flag
from debox.core.params import FieldInfo, describe, list_type
from debox.dispatch import OperationInfo
from debox.session import NAMES

GLOBAL_VALUES = {"--tenant": "active-tenants", "--environment": None}  # flag -> `complete` type
TOP_COMMANDS = ["completion", "doctor"]
NOT_ARTIFACTS = {
    "tenants",
    "active-tenants",
    "scope_path",
    "dir_entry",
    "artifact_type",
    "trash",
    "task",
    "run",
    "operation",
    "platform",
    "lake",  # an alias, not an artifact's name
    "dropped_table",  # a trash id
}  # `complete` types that @last does not apply to
SHELLS = ("bash", "zsh", "powershell")

SCRIPTS = {
    "bash": """\
# debox completion for bash: add `eval "$(debox completion bash)"` to ~/.bashrc
_debox() {
    # copy the words before changing IFS: bash 3.2 joins a quoted array slice with IFS
    local words=("${COMP_WORDS[@]:1:COMP_CWORD}")
    local IFS=$'\\n'
    COMPREPLY=($(debox _complete "${words[@]}" 2>/dev/null))
}
complete -o default -F _debox debox
""",
    "zsh": """\
# debox completion for zsh: add `eval "$(debox completion zsh)"` to ~/.zshrc (after compinit)
(( $+functions[compdef] )) || { autoload -U compinit && compinit; }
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


def _names(kind: str | None, typed: dict[str, str] | None = None, prefix: str = "") -> list[str]:
    source = NAMES.get(kind) if kind else None
    return source(typed or {}, prefix) if source else []


def values(f: FieldInfo, typed: dict[str, str] | None = None, prefix: str = "") -> list[str]:
    return [str(c) for c in f.choices] if f.choices else _names(f.complete, typed, prefix)


def _completions(f: FieldInfo, typed: dict[str, str] | None = None, prefix: str = "") -> list[str]:
    """Values to offer on Tab: choices, known names and, for artifact names, the shortcuts."""
    words = values(f, typed, prefix)
    if f.complete and f.complete not in NOT_ARTIFACTS:
        words.append("@last")
    elif f.complete == "run":
        words.append("@last-run")
    return words


def _join_equals(words: list[str]) -> list[str]:
    """bash splits `--mode=lo` into `--mode`, `=`, `lo`: read that as `--mode lo`."""
    if len(words) >= 2 and words[-1] == "=":
        words = [*words[:-1], ""]
    return [w for i, w in enumerate(words) if w != "=" or i == len(words) - 1]


def candidates(words: list[str], ops: list[OperationInfo]) -> list[str]:
    words = _join_equals(words)
    cur = words[-1] if words else ""
    if cur.startswith("--") and "=" in cur:  # zsh / PowerShell keep `--mode=lo` whole
        name, _, part = cur.partition("=")
        return [f"{name}={c}" for c in candidates([*words[:-1], name, part], ops)]
    try:
        return [c for c in _candidates(words, ops) if c.startswith(words[-1] if words else "")]
    except Exception:  # Tab must never print a traceback
        return []


def _candidates(words: list[str], ops: list[OperationInfo]) -> list[str]:
    *done, cur = words or [""]
    prev = done[-1] if done else None
    if prev in GLOBAL_VALUES:
        return _names(GLOBAL_VALUES[prev])
    rest, skip, given = [], None, {}
    for w in done:
        if skip:
            given[skip], skip = w, None
        elif w in GLOBAL_VALUES:
            skip = w
        elif w != "--json":
            rest.append(w)
    tree = groups(ops)
    if not rest:
        return [*sorted(tree), *TOP_COMMANDS, *GLOBAL_FLAGS]
    if rest[0] == "completion":
        return list(SHELLS) if len(rest) == 1 else []
    if rest[0] not in tree:
        return []
    if len(rest) == 1:  # `fetch-many` is an alias of `fetch_many`: offered once a dash is typed
        names = tree[rest[0]]
        return sorted(n.replace("_", "-") for n in names) if "-" in cur else sorted(names)
    info = tree[rest[0]].get(rest[1].replace("-", "_"))
    if info is None:
        return []
    fields = describe(info.params_cls)
    takes_value = {flag(f): f for f in fields if not f.positional and not is_bool(f)}
    positional = [f for f in fields if f.positional]
    # params given so far (and "--tenant"), for completions that depend on them
    typed: dict[str, str] = {k: v for k, v in given.items() if k == "--tenant"}
    used, skip, at = 0, None, {}
    listed: list[str] = []  # the words a list positional took: not offered again
    for i, w in enumerate(rest[2:], 2):
        if skip:
            typed[skip.name], skip = w, None
        elif w.startswith("-"):
            skip = takes_value.get(w)
        elif used < len(positional):
            typed[positional[used].name], at[positional[used].name] = w, i
            if list_type(positional[used].type) is None:  # a list takes every word after it
                used += 1
            else:
                listed.append(w)
    of = next((f for f in fields if f.params_of), None)
    if of is not None and of.params_of in at:  # the words after OPERATION are its own
        group, _, name = typed[of.params_of].partition(".")
        tenant = [w for k, v in given.items() if k == "--tenant" for w in (k, v)]
        return _candidates([*tenant, group, name, *rest[at[of.params_of] + 1 :], cur], ops)
    if prev in takes_value:
        return _completions(takes_value[prev], typed, cur)
    if cur.startswith("-"):
        flags = [flag(f) for f in fields if not f.positional]
        flags += ["--no-" + flag(f)[2:] for f in fields if not f.positional and is_bool(f)]
        return [*flags, "--json", "--tenant", "--environment", "--help"]
    if used == len(positional):
        return []
    return [c for c in _completions(positional[used], typed, cur) if c not in listed]
