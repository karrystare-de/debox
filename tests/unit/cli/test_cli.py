from __future__ import annotations

import builtins
import dataclasses
import json
import shutil
import subprocess
import sys
from collections.abc import Mapping

import pytest

from debox import __version__
from debox.cli import main
from debox.core.config import Config
from debox.core.params import Params, describe


def run(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def acme(capsys):
    assert run(capsys, "tenant", "create", "acme")[0] == 0


def tty(monkeypatch):
    """Call inside the test body: capsys swaps sys.stdout only once the test starts."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


@pytest.fixture
def no_tty(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0 and __version__ in capsys.readouterr().out


def test_cli_generated_from_params(dummy, acme, capsys):
    code, out, err = run(
        capsys, "echo", "say", "hi", "--color", "red", "--times", "2", "--display-name", "X"
    )
    assert code == 0, err
    assert "text: hi" in out and "times: 2" in out and "tenant: acme" in out
    with pytest.raises(SystemExit):
        main(["echo", "say", "--help"])
    out = capsys.readouterr().out
    for word in ("--display-name", "TEXT", "{loud,soft}", "Text to echo.", "--times"):
        assert word in out
    assert "--text" not in out and "--token" in out


def test_dataset_write_from_the_cli_is_refused_before_it_is_planned(acme, capsys):
    """The CLI cannot pass rows: `debox dataset write` stops in main, before a runtime is
    picked (with no lake, planning would say LAKE_NOT_FOUND), and points to what works."""
    code, out, err = run(capsys, "dataset", "write", "nolake.orders", "--tenant", "acme")
    assert code != 0 and out == ""
    assert "VALUE_REQUIRED" in err and "LAKE_NOT_FOUND" not in err
    assert "s.dataset.write(" in err and "--to" in err
    code, out, _ = run(capsys, "runs", "recent", "--tenant", "acme", "--json")
    assert "dataset.write" not in out  # never run, so never recorded


def test_dataset_write_in_a_terminal_is_refused_before_any_prompt(acme, monkeypatch, capsys):
    """The CLI never has the rows, so a terminal is not asked for the table first: the
    refusal comes before the prompts, whatever the params."""
    tty(monkeypatch)
    prompts = []
    monkeypatch.setattr(builtins, "input", lambda p="": prompts.append(p) or "sales.orders")
    code, out, err = run(capsys, "dataset", "write", "--tenant", "acme")
    assert prompts == []
    assert code != 0 and out == ""
    assert err.splitlines()[0].startswith("error VALUE_REQUIRED: dataset.write takes its data")
    assert "s.dataset.write(" in err and "--to" in err
    code, out, _ = run(capsys, "--json", "dataset", "write", "--tenant", "acme")
    assert json.loads(out)["errors"][0]["code"] == "VALUE_REQUIRED"  # not INVALID_PARAMS
    assert prompts == []


def test_global_flags_after_the_command(dummy, acme, capsys):
    code, out, _ = run(capsys, "echo", "say", "hi", "--color", "red", "--tenant", "acme", "--json")
    assert code == 0 and json.loads(out)["report"]["tenant"] == "acme"


def test_cli_prompts_for_missing_in_tty(dummy, acme, monkeypatch, capsys):
    tty(monkeypatch)
    answers = iter(["hi", "2"])
    prompts = []
    monkeypatch.setattr(builtins, "input", lambda p="": prompts.append(p) or next(answers))
    code, out, err = run(capsys, "echo", "say")
    assert code == 0, err
    assert "text: hi" in out and "color: blue" in out
    assert "1) red" in out and "2) blue" in out
    assert any("text" in p for p in prompts) and any("color" in p for p in prompts)


def test_cli_prompts_secret_with_getpass(dummy, acme, monkeypatch, capsys):
    tty(monkeypatch)
    import getpass

    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail("secret read with input"))
    seen = []
    monkeypatch.setattr(getpass, "getpass", lambda p="": seen.append(p) or "s3cret")
    code, out, err = run(capsys, "echo", "login")
    assert code == 0, err
    assert len(seen) == 1 and "password" in seen[0] and "length: 6" in out and "s3cret" not in out


def test_cli_does_not_prompt_in_json_mode(dummy, acme, monkeypatch, capsys):
    tty(monkeypatch)
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail("prompted"))
    code, out, _ = run(capsys, "--json", "echo", "say")
    assert code == 2 and json.loads(out)["errors"][0]["code"] == "INVALID_PARAMS"


def test_cli_non_tty_missing_gives_hint(dummy, acme, no_tty, capsys):
    code, out, err = run(capsys, "echo", "say")
    assert code == 2 and out == ""
    lines = err.splitlines()
    assert lines[0].startswith("error INVALID_PARAMS: ")
    assert lines[1].startswith("hint: ")
    assert "--color" in err and "TEXT" in err and "`color`" not in err


def test_flag_hint_uses_dashes(dummy, acme, capsys):
    code, _, err = run(capsys, "echo", "say", "hi", "--color", "red", "--times", "x")
    assert code == 2 and "--times" in err


def test_json_flag_prints_contract(capsys):
    code, out, _ = run(capsys, "--json", "tenant", "create", "acme")
    assert code == 0
    data = json.loads(out)
    assert data["schema_version"] == 1 and data["status"] == "success"
    assert data["operation"] == "tenant.create" and data["report"]["name"] == "acme"
    code, out, _ = run(capsys, "tenant", "list", "--json")
    assert [t["name"] for t in json.loads(out)["report"]["tenants"]] == ["acme"]
    code, out, _ = run(capsys, "--json", "tenant", "show", "acmee")
    data = json.loads(out)
    assert code == 3 and data["status"] == "failed"
    assert data["errors"][0]["code"] == "TENANT_NOT_FOUND" and "acme" in data["errors"][0]["hint"]


def test_plain_output_is_table_and_key_values(capsys):
    run(capsys, "tenant", "create", "acme", "--display-name", "Acme Corp")
    run(capsys, "tenant", "create", "beta")
    code, out, _ = run(capsys, "tenant", "list")
    lines = out.splitlines()
    assert code == 0 and lines[0].split()[:2] == ["name", "display_name"]
    assert lines[1].startswith("acme ") and "Acme Corp" in lines[1]
    assert "{" not in out
    code, out, _ = run(capsys, "tenant", "show", "acme")
    assert "name: acme" in out.splitlines() and "status: active" in out.splitlines()


def test_errors_print_code_message_and_hint(capsys):
    code, out, err = run(capsys, "tenant", "show", "nope")
    assert code == 3 and out == ""
    assert err.splitlines()[0] == "error TENANT_NOT_FOUND: tenant 'nope' does not exist"
    assert err.splitlines()[1].startswith("hint: ")


def test_tenant_required_for_module_commands(dummy, capsys):
    run(capsys, "tenant", "create", "acme")
    run(capsys, "tenant", "create", "beta")
    code, _, err = run(capsys, "echo", "say", "hi", "--color", "red")
    assert code == 2 and "TENANT_REQUIRED" in err and "acme, beta" in err
    code, out, _ = run(capsys, "--tenant", "beta", "echo", "say", "hi", "--color", "red")
    assert code == 0 and "tenant: beta" in out
    code, _, err = run(capsys, "--tenant", "acmee", "echo", "say", "hi", "--color", "red")
    assert code == 3 and "TENANT_NOT_FOUND" in err and "acme" in err


def test_tenant_commands_ignore_a_missing_env_tenant(monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_TENANT", "demo")
    code, _, err = run(capsys, "tenant", "create", "demo")
    assert code == 0, err


@pytest.mark.parametrize(
    "kind,code", [("not_found", 3), ("permission", 4), ("partial", 5), ("conflict", 1)]
)
def test_exit_codes(dummy, acme, capsys, kind, code):
    assert run(capsys, "echo", "fail", kind)[0] == code


def test_warnings_go_to_stderr_with_hint(dummy, acme, capsys):
    code, _, err = run(capsys, "echo", "say", "hi", "--color", "red", "--mode", "loud")
    assert code == 0 and "warning ECHO_WARN: just a warning" in err and "hint: ignore it" in err


def test_last_shortcut_not_available_yet(dummy, acme, capsys):
    code, _, err = run(capsys, "echo", "say", "@last", "--color", "red")
    assert code == 3 and "error NOT_AVAILABLE" in err and "hint: " in err
    code, _, err = run(capsys, "echo", "say", "@last-run", "--color", "red")
    assert code == 3 and "NOT_AVAILABLE" in err


def test_unknown_command_suggests(capsys):
    code, _, err = run(capsys, "tenat", "list")
    assert code == 2 and "Did you mean `tenant`?" in err and err.startswith("error ")
    code, out, _ = run(capsys, "--json", "tenat", "list")
    assert code == 2 and json.loads(out)["errors"][0]["category"] == "INVALID_INPUT"
    code, _, err = run(capsys, "tenant", "lst")
    assert code == 2 and "Did you mean `list`?" in err


def test_group_without_operation_lists_operations(capsys):
    code, _, err = run(capsys, "tenant")
    assert code == 2 and "create" in err and "archive" in err


def test_completion_lists_operations_and_fields(dummy, acme, capsys):
    def complete(*words):
        code, out, _ = run(capsys, "_complete", *words)
        assert code == 0
        return out.split()

    top = complete("")
    assert {"tenant", "echo", "completion", "--json", "--tenant"} <= set(top)
    assert "_complete" not in top
    assert complete("te") == ["tenant"]
    assert complete("tenant", "") == ["archive", "create", "list", "show", "unarchive"]
    flags = complete("echo", "say", "--")
    assert {"--color", "--times", "--display-name", "--mode", "--json"} <= set(flags)
    assert "--text" not in flags
    assert complete("echo", "say", "--mode", "") == ["loud", "soft"]
    assert complete("echo", "say", "hi", "--color", "r") == ["red"]
    # artifact names arrive with Task 13; the shortcuts are offered already
    assert complete("echo", "say", "--lake", "") == ["@last"]  # @last-run only for runs
    assert complete("echo", "say", "--mode", "=", "") == ["loud", "soft"]  # bash: --mode=
    assert complete("echo", "say", "--mode", "=", "l") == ["loud"]
    assert complete("echo", "say", "--mode=l") == ["--mode=loud"]  # zsh, PowerShell
    assert complete("tenant", "show", "") == ["acme"]
    assert complete("--tenant", "a") == ["acme"]
    run(capsys, "tenant", "create", "old")
    run(capsys, "tenant", "archive", "old")
    assert complete("--tenant", "") == ["acme"]  # archived tenants are left out
    assert complete("tenant", "unarchive", "") == ["acme", "old"]
    assert complete("--json", "tenant", "") == complete("tenant", "")
    code, out, _ = run(capsys, "completion", "zsh")
    assert "compinit" in out and "autoload -U compinit" in out
    for shell, word in (("bash", "complete -"), ("zsh", "compdef"), ("powershell", "Register-")):
        code, out, _ = run(capsys, "completion", shell)
        assert code == 0 and word in out and "_complete" in out


def test_hidden_tenant_command_resolves(capsys):
    code, _, err = run(capsys, "_tenant")
    assert code == 2 and "TENANT_REQUIRED" in err
    run(capsys, "tenant", "create", "acme")
    assert run(capsys, "_tenant")[1] == "acme\n"
    assert run(capsys, "_tenant", "acme")[1] == "acme\n"
    code, _, err = run(capsys, "_tenant", "acmee")
    assert code == 3 and "Did you mean 'acme'?" in err


def test_partial_prints_warning(dummy, acme, capsys):
    code, out, err = run(capsys, "echo", "fail", "partial")
    assert code == 5 and "done: 1" in out
    assert "warning PARTIAL: " in err
    assert "warning ECHO_SKIPPED: 1 item skipped" in err and "hint: retry it" in err


def test_secret_dash_reads_stdin_when_not_a_tty(dummy, acme, no_tty, monkeypatch, capsys):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("s3cret\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    code, out, err = run(capsys, "echo", "login", "--password", "-")
    assert code == 0, err
    assert "length: 6" in out and "s3cret" not in out + err


def test_secret_dash_uses_getpass_in_tty(dummy, acme, monkeypatch, capsys):
    import getpass

    tty(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda p="": "abc")
    code, out, _ = run(capsys, "echo", "login", "--password", "-")
    assert code == 0 and "length: 3" in out


def test_secret_help_explains_dash(dummy, capsys):
    with pytest.raises(SystemExit):
        main(["echo", "login", "--help"])
    assert "pass - to type it hidden" in " ".join(capsys.readouterr().out.split())


def test_json_without_command_prints_contract(capsys):
    for argv in (["--json"], ["--json", "tenant"]):
        code, out, _ = run(capsys, *argv)
        data = json.loads(out)
        assert code == 2 and data["errors"][0]["code"] == "INVALID_ARGS"
        assert "debox" in data["errors"][0]["hint"] and "--help" in data["errors"][0]["hint"]


def test_prompt_reasks_on_bad_answers(dummy, acme, monkeypatch, capsys):
    tty(monkeypatch)
    answers = iter(["hi", "9", "green", "2"])
    monkeypatch.setattr(builtins, "input", lambda p="": next(answers))
    code, out, err = run(capsys, "echo", "say")
    assert code == 0, err
    assert "color: blue" in out and next(answers, None) is None
    answers2 = iter(["x", "3"])
    monkeypatch.setattr(builtins, "input", lambda p="": next(answers2))
    code, out, err = run(capsys, "echo", "count")
    assert code == 0, err
    assert "n: 3" in out and "got 'x'" in out


def test_tenant_flag_on_tenant_commands_warns(capsys):
    code, _, err = run(capsys, "--tenant", "acme", "tenant", "list")
    assert code == 0 and "warning " in err and "--tenant has no effect" in err


def test_plain_cells_escape_control_characters():
    from debox.api.rows import cell

    assert cell("a\nb\x1b[31mc") == "a\\nb\\x1b[31mc"


def test_cli_builds_one_session(dummy, acme, monkeypatch, capsys):
    from debox.dispatch import Dispatcher

    made = []
    orig = Dispatcher.__init__
    monkeypatch.setattr(
        Dispatcher, "__init__", lambda self, *a, **k: made.append(1) or orig(self, *a, **k)
    )
    assert run(capsys, "echo", "say", "hi", "--color", "red")[0] == 0
    assert run(capsys, "tenant", "list")[0] == 0
    assert len(made) == 2


# Windows "bash" is the WSL launcher, not a POSIX bash for the completion script.
@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs POSIX bash")
def test_bash_script_passes_each_word(capsys):
    main(["completion", "bash"])
    script = capsys.readouterr().out
    probe = (
        script
        + 'debox() { shift; for w in "$@"; do echo "[$w]"; done; }\n'
        + 'COMP_WORDS=(debox tenant ""); COMP_CWORD=2; _debox; printf "%s|" "${COMPREPLY[@]}"\n'
    )
    out = subprocess.run(["bash", "-c", probe], capture_output=True, text=True).stdout
    assert out == "[tenant]|[]|"


def test_unknown_flag_suggests_closest(capsys, acme, dummy):
    code, _, err = run(capsys, "echo", "say", "hi", "--color", "red", "--display_name", "x")
    assert code == 2 and "Did you mean `--display-name`?" in err
    assert "debox echo say --help" in err


@pytest.mark.parametrize(
    "words",
    [
        ["install", "dev", "--pakage", "UNKNOWN-S3CRET-7"],
        ["install", "dev", "--pakage=UNKNOWN-S3CRET-7"],
        ["install", "dev", "--pakage", "-UNKNOWN-S3CRET-7"],
        ["install", "dev", "-UNKNOWN-S3CRET-7"],
        ["list", "UNKNOWN-S3CRET-7"],
        ["remove", "dev", "--dry-run=UNKNOWN-S3CRET-7"],
        ["create", "dev", "--e=UNKNOWN-S3CRET-7"],
    ],
)
def test_unknown_words_are_never_echoed_only_a_flag_is_named(capsys, acme, words):
    # a word the parser does not take may be a value (a password): only `--flag` is named
    for json_ in ([], ["--json"]):
        code, out, err = run(capsys, "runtimes", *words, *json_)
        assert code == 2 and "UNKNOWN-S3CRET-7" not in out + err, out + err
        said = out + err
        if "--pakage" in words[2:3] or words[2:3] == ["--pakage=UNKNOWN-S3CRET-7"]:
            assert "`--pakage`" in said and "Did you mean `--package`?" in said
        assert f"debox runtimes {words[0]} --help" in said
        if "--dry-run=UNKNOWN-S3CRET-7" in words:
            assert "`--dry-run` takes no value" in said
        if "--e=UNKNOWN-S3CRET-7" in words:
            assert "ambiguous option: --e could match" in said


def test_bare_words_after_a_flag_say_positional_words_go_together(capsys, acme):
    # `install dev db --kit a dataset`: `dataset` is a second run of positional words
    for json_ in ([], ["--json"]):
        code, out, err = run(
            capsys, "runtimes", "install", "dev", "db", "--kit", "a", "UNKNOWN-S3CRET-7", *json_
        )
        said = out + err
        assert code == 2 and "UNKNOWN-S3CRET-7" not in said, said
        assert "Positional words go together, before the flags" in said
    code, out, err = run(capsys, "runtimes", "list", "UNKNOWN-S3CRET-7")  # no positional list
    assert code == 2 and "Positional words" not in out + err
    code, out, err = run(capsys, "runtimes", "install", "dev", "--pakage", "UNKNOWN-S3CRET-7")
    assert code == 2 and "Positional words" not in out + err  # a flag was named: no such hint


def test_an_options_invalid_choice_never_echoes_its_value():
    # no operation flag has argparse choices today; the parser still holds the line
    from debox.cli.main import ArgError, Parser

    parser = Parser(prog="debox x")
    parser.add_argument("--mode", choices=["fast", "slow"])
    parser.add_argument("word", nargs="?")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("create")
    with pytest.raises(ArgError) as err:
        parser.parse_args(["--mode", "UNKNOWN-S3CRET-7"])
    assert "UNKNOWN-S3CRET-7" not in err.value.message + err.value.hint
    assert "argument --mode: invalid choice" in err.value.message and "fast" in err.value.message
    with pytest.raises(ArgError) as err:  # a sub-command keeps its name for the close match
        parser.parse_args(["creat"])
    assert "Did you mean `create`?" in err.value.hint


def test_plain_shows_empty_containers_as_none():
    from debox.cli.render import plain

    assert plain({"a": [], "b": {}, "c": [1], "d": None}) == "a: none\nb: none\nc: 1\nd: -"


@pytest.fixture
def echo_plugin(acme, monkeypatch):
    """The echo plugin in the CLI, run through an inline executor (until runtimes exist)."""
    import importlib

    import debox_echo
    from debox import modules
    from debox.testing import inline_session

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, debox_echo.MODULE))

    def session(tenant=None, environment=None):
        return inline_session(tenant or "acme")

    monkeypatch.setattr(importlib.import_module("debox.cli.main"), "session", session)


def test_cli_fetch_many_non_tty_first_batch_only(echo_plugin, no_tty, monkeypatch, capsys):
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail("asked for more"))
    code, out, err = run(capsys, "echo", "fetch-many", "--n", "7", "--size", "3")
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0].split() == ["id", "name"]
    assert [line.split()[0] for line in lines[1:]] == ["0", "1", "2"]

    code, out, err = run(capsys, "echo", "fetch_many", "--n", "7", "--size", "3", "--json")
    assert code == 0, err
    data = json.loads(out)
    assert [r["id"] for r in data["value"]] == [0, 1, 2]
    # the cursor was closed after the first batch: its source too, and its run finished
    assert data["status"] == "success" and data["report"]["done"] is True
    assert data["report"]["closed"] == 1 and data["metrics"] == {"rows": 3, "batches": 1}
    code, out, _ = run(capsys, "runs", "show", data["run_id"], "--json")
    assert json.loads(out)["report"]["status"] == "success"


def test_cli_fetch_many_pages_in_a_terminal(echo_plugin, monkeypatch, capsys):
    tty(monkeypatch)
    asked = []
    answers = iter(["y", "n"])
    monkeypatch.setattr(builtins, "input", lambda p="": asked.append(p) or next(answers))
    code, out, err = run(capsys, "echo", "fetch-many", "--n", "8", "--size", "3")
    assert code == 0, err
    assert asked == ["more? [y/N] ", "more? [y/N] "]
    rows = [line.split()[0] for line in out.splitlines() if line.split()[0].isdigit()]
    assert rows == ["0", "1", "2", "3", "4", "5"]


def test_completion_knows_the_dashed_aliases(echo_plugin, capsys):
    def complete(*words):
        code, out, _ = run(capsys, "_complete", *words)
        assert code == 0
        return out.split()

    assert complete("echo", "fetch-") == ["fetch-all", "fetch-many", "fetch-one"]
    assert "fetch-many" not in complete("echo", "")  # one name each unless a dash is typed
    assert {"--n", "--size", "--json"} <= set(complete("echo", "fetch-many", "--"))
    assert complete("echo", "fetch-many", "--") == complete("echo", "fetch_many", "--")


def test_cli_fetch_all_prints_the_table(echo_plugin, capsys):
    code, out, err = run(capsys, "echo", "fetch-all", "--n", "5", "--max-rows", "2")
    assert code == 5  # partial: truncated
    assert [line.split()[0] for line in out.splitlines()[1:]] == ["0", "1"]
    assert "TRUNCATED" in err and "fetch_many" in err


@pytest.fixture
def file_plugin(acme, monkeypatch):
    """A module whose operation takes a FileSource, to see how the CLI reads its positionals."""
    import importlib
    from dataclasses import dataclass

    from debox import modules
    from debox.core.config import ModuleConfig
    from debox.dispatch import Handler, ModuleSpec, Outcome
    from debox.dispatch.files import FileSource
    from debox.testing import inline_session

    @dataclass(frozen=True, kw_only=True)
    class ReadP(FileSource):
        pass

    class Read(Handler):
        """Report the file named."""

        name = "filesrc.read"
        module = "filesrc"
        params_cls = ReadP
        safety_tier = "S0"

        def on_handle(self, request):
            p = request.params
            return Outcome(report={"scope": p.scope, "dir": p.dir, "name": p.name, "json": p.json})

    class Options(Handler):
        """Check the file named and report its option block."""

        name = "filesrc.options"
        module = "filesrc"
        params_cls = ReadP
        safety_tier = "S0"

        def on_handle(self, request):
            request.params.check()
            return Outcome(report={"options": request.params.options().to_dict()})

    spec = ModuleSpec("filesrc", ModuleConfig, (Read, Options))
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, spec))
    monkeypatch.setattr(
        importlib.import_module("debox.cli.main"),
        "session",
        lambda tenant=None, environment=None: inline_session(tenant or "acme"),
    )


def test_cli_splits_dir_name(file_plugin, capsys):
    code, out, err = run(capsys, "filesrc", "read", "landing", "2026/12/orders.csv", "--json")
    assert code == 0, out + err
    got = json.loads(out)["report"]
    assert got == {"scope": "landing", "dir": "2026/12", "name": "orders.csv", "json": {}}
    code, out, err = run(capsys, "filesrc", "read", "landing", "orders.csv", "--json")
    assert json.loads(out)["report"] == {
        "scope": "landing",
        "dir": "",
        "name": "orders.csv",
        "json": {},
    }
    code, out, err = run(  # an explicit --dir is never overridden
        capsys, "filesrc", "read", "landing", "a/b.csv", "--dir", "x", "--json"
    )
    assert (
        json.loads(out)["report"]["dir"] == "x" and json.loads(out)["report"]["name"] == "a/b.csv"
    )


def test_field_named_like_a_global_flag_gets_its_own_flag(file_plugin, capsys):
    with pytest.raises(SystemExit):
        main(["filesrc", "read", "--help"])
    out = capsys.readouterr().out
    assert "--json-opts" in out and "--csv" in out


@dataclasses.dataclass(frozen=True, kw_only=True)
class PrettyOpts(Config):
    pretty: bool = False


@dataclasses.dataclass(frozen=True, kw_only=True)
class GlobalNameParams(Params):
    json: PrettyOpts | None = None
    tenant_name: str = ""


def test_only_an_option_block_gets_the_opts_suffix():
    from debox.cli.render import flag

    fields = describe(GlobalNameParams)
    assert [flag(f) for f in fields] == ["--json-opts", "--tenant-name"]
    plain = dataclasses.replace(fields[0], type=str)  # refused at registration
    assert flag(plain) == "--json"


def test_json_opts_flag_fills_the_json_block(file_plugin, capsys):
    code, out, err = run(
        capsys,
        "filesrc",
        "read",
        "landing",
        "a.json",
        "--json-opts",
        '{"records": "rows"}',
        "--json",
    )
    assert code == 0, out + err
    assert json.loads(out)["report"]["json"] == {"records": "rows"}


@pytest.mark.parametrize("arg", ["a/", "/x.csv"])
def test_cli_refuses_a_dir_name_with_no_folder_or_no_name(file_plugin, capsys, arg):
    code, out, err = run(capsys, "filesrc", "read", "landing", arg, "--json")
    assert code != 0
    (e,) = json.loads(out)["errors"]
    assert e["code"] == "INVALID_ARGS" and e["hint"]


def test_csv_block_with_a_json_list_from_the_cli(file_plugin, capsys):
    code, out, err = run(
        capsys,
        "filesrc",
        "options",
        "landing",
        "a.csv",
        "--csv",
        '{"null_values": ["", "NA"]}',
        "--json",
    )
    assert code == 0, out + err
    assert json.loads(out)["report"]["options"]["null_values"] == ["", "NA"]


@pytest.mark.parametrize("op", ["write-file", "write-parquet", "write_file", "copy-in"])
def test_renamed_flag_points_at_its_replacement(capsys, acme, op):
    code, _, err = run(capsys, "storage", op, "work", "a.csv", "--overwrite")
    assert code == 2 and "Did you mean `--if-exists overwrite`?" in err
    assert "--version" not in err


# -- list params: a repeated flag, several positional words -----------------------------------


def cli_params(*argv):
    """The operation and params the real CLI reads from `argv` (parsed, not run)."""
    from debox.cli.main import PREFIX, build_parser
    from debox.core.params import parse
    from debox.session import operations

    args, extra = build_parser(operations()).parse_known_args(list(argv))
    assert not extra, extra
    raw = {k[len(PREFIX) :]: v for k, v in vars(args).items() if k.startswith(PREFIX)}
    return args.info.name, parse(args.info.params_cls, raw, from_cli=True)


def test_a_list_param_takes_several_values():
    op, p = cli_params(
        "runtimes", "install", "default", "db[oracle]", "dataset",
        "--kit", "fixedwidth", "--kit", "activemq", "--package", "requests",
    )  # fmt: skip
    assert op == "runtimes.install"
    assert p.name == "default" and p.features == ("db[oracle]", "dataset")
    assert p.kit == ("fixedwidth", "activemq") and p.package == ("requests",)  # none dropped
    assert cli_params("runtimes", "install", "dev", "--kit", "a", "db")[1].features == ("db",)
    assert cli_params("runtimes", "install", "dev")[1].features == ()


def test_a_json_list_still_gives_several_values():
    _, p = cli_params("runtimes", "install", "dev", '["db", "dataset"]', "--kit", '["a", "b"]')
    assert p.features == ("db", "dataset") and p.kit == ("a", "b")


def test_other_modules_list_params_take_several_values(echo_plugin):
    _, p = cli_params(
        "echo",
        "fetch-all",
        "--n",
        "1",
        "--to",
        "t",
        "--mode",
        "merge",
        "--keys",
        "id",
        "--keys",
        "k",
    )
    assert p.keys == ("id", "k")
    _, p = cli_params("artifacts", "tag", "A1", "q3", "finance")
    assert p.tags == ["q3", "finance"]
    assert cli_params("artifacts", "tag", "A1", "q3,finance")[1].tags == "q3,finance"  # its own
    assert cli_params("artifacts", "find", "--tags", "a", "--tags", "b")[1].tags == ["a", "b"]


def test_list_params_in_help_and_usage(capsys):
    with pytest.raises(SystemExit):
        main(["runtimes", "install", "--help"])
    out = capsys.readouterr().out
    assert "[FEATURES ...]" in out and "--kit KIT" in out
    assert "(default: ())" not in out


# -- mapping params: KEY=VALUE words, or one JSON object --------------------------------------


@pytest.fixture
def pairs_plugin(monkeypatch):
    """A module whose operation takes a mapping of settings."""
    from dataclasses import dataclass, field

    from debox import modules
    from debox.core.config import ModuleConfig
    from debox.dispatch import Handler, ModuleSpec, Outcome

    @dataclass(frozen=True, kw_only=True)
    class SetP(Params):
        settings: Mapping[str, str | int | float | bool] = field(
            default_factory=dict, metadata={"help": "Settings."}
        )

    class Set(Handler):
        """Report the settings."""

        name = "pairs.set"
        module = "pairs"
        params_cls = SetP
        safety_tier = "S0"

        def on_handle(self, request):
            return Outcome(report={"settings": dict(request.params.settings)})

    spec = ModuleSpec("pairs", ModuleConfig, (Set,))
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, spec))


def test_a_mapping_param_takes_repeated_key_value_flags(pairs_plugin, capsys):
    _, p = cli_params("pairs", "set", "--settings", "host=db1", "--settings", "port=1521")
    assert p.settings == {"host": "db1", "port": 1521}
    assert cli_params("pairs", "set", "--settings", '{"host": "db2"}')[1].settings == {
        "host": "db2"
    }
    assert cli_params("pairs", "set")[1].settings == {}
    with pytest.raises(SystemExit):
        main(["pairs", "set", "--help"])
    assert "KEY=VALUE" in capsys.readouterr().out


# -- the `ask` marker: an optional field asked for in a terminal --------------------------------


@pytest.fixture
def asks_plugin(acme, monkeypatch):
    """A module whose operation has optional fields marked `ask` (one of them secret)."""
    from dataclasses import dataclass, field

    from debox import modules
    from debox.core.config import ModuleConfig
    from debox.dispatch import Handler, ModuleSpec, Outcome

    @dataclass(frozen=True, kw_only=True)
    class AddP(Params):
        name: str = field(metadata={"help": "A name.", "positional": True})
        secret: str | None = field(
            default=None, metadata={"help": "Its secret.", "secret": True, "ask": True}
        )
        note: str | None = field(default=None, metadata={"help": "A note.", "ask": True})

    class Add(Handler):
        """Report what was given, never the secret."""

        name = "asks.add"
        module = "asks"
        params_cls = AddP
        safety_tier = "S0"

        def on_handle(self, request):
            p = request.params
            length = None if p.secret is None else len(p.secret)
            return Outcome(report={"name": p.name, "length": length, "note": p.note})

    spec = ModuleSpec("asks", ModuleConfig, (Add,))
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, spec))


def test_an_ask_field_is_asked_for_in_a_terminal_secret_hidden(asks_plugin, monkeypatch, capsys):
    import getpass

    tty(monkeypatch)
    hidden, asked = [], []
    monkeypatch.setattr(getpass, "getpass", lambda p="": hidden.append(p) or "s3cret")
    monkeypatch.setattr(builtins, "input", lambda p="": asked.append(p) or "")  # Enter: none
    code, out, err = run(capsys, "asks", "add", "x", "--json")
    assert code == 0 and not hidden and not asked  # --json never asks
    code, out, err = run(capsys, "asks", "add", "x")
    assert code == 0, err
    assert len(hidden) == 1 and "secret" in hidden[0] and "Enter" in hidden[0]
    assert len(asked) == 1 and "note" in asked[0]
    assert "length: 6" in out and "s3cret" not in out and "note: -" in out


def test_an_ask_field_given_or_outside_a_terminal_is_not_asked(asks_plugin, no_tty, capsys):
    code, out, err = run(capsys, "asks", "add", "x", "--note", "n")
    assert code == 0, err
    assert "length: -" in out and "note: n" in out


# -- the `confirm` marker: a value typed twice in a terminal -----------------------------------


@pytest.fixture
def confirms_plugin(acme, monkeypatch):
    """A module whose operation takes a file first (`ask`), then a secret marked `confirm`."""
    from dataclasses import dataclass, field

    from debox import modules
    from debox.core.config import ModuleConfig
    from debox.dispatch import Handler, ModuleSpec, Outcome

    @dataclass(frozen=True, kw_only=True)
    class SealP(Params):
        path: str | None = field(default=None, metadata={"help": "A file.", "ask": True})
        passphrase: str = field(
            metadata={"help": "Its passphrase.", "secret": True, "confirm": True}
        )

    class Seal(Handler):
        """Report what was given, never the passphrase."""

        name = "confirms.seal"
        module = "confirms"
        params_cls = SealP
        safety_tier = "S0"

        def on_handle(self, request):
            p = request.params
            return Outcome(report={"path": p.path, "length": len(p.passphrase)})

    spec = ModuleSpec("confirms", ModuleConfig, (Seal,))
    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, spec))


def typed(monkeypatch, *answers: str) -> list[tuple[str, str]]:
    """Answer each prompt from `answers`, in order; return what was asked, and how (`input`
    or `getpass`, hidden)."""
    import getpass

    asked: list[tuple[str, str]] = []
    left = iter(answers)

    def answer(how: str):
        return lambda prompt="": asked.append((how, prompt)) or next(left)

    monkeypatch.setattr(builtins, "input", answer("input"))
    monkeypatch.setattr(getpass, "getpass", answer("getpass"))
    return asked


def test_a_confirm_field_is_asked_twice_after_the_file(confirms_plugin, monkeypatch, capsys):
    tty(monkeypatch)
    asked = typed(monkeypatch, "out.bin", "pass-word-1", "pass-word-1")
    code, out, err = run(capsys, "confirms", "seal")
    assert code == 0, out + err
    assert [how for how, _ in asked] == ["input", "getpass", "getpass"]  # the file first
    assert asked[0][1].startswith("path (")
    assert asked[1][1].startswith("passphrase (") and asked[2][1] == "passphrase (again): "
    assert "length: 11" in out and "path: out.bin" in out and "pass-word-1" not in out + err


def test_a_confirm_mismatch_asks_again(confirms_plugin, monkeypatch, capsys):
    tty(monkeypatch)
    asked = typed(monkeypatch, "out.bin", "typo-1", "type-1", "right-22", "right-22")
    code, out, err = run(capsys, "confirms", "seal")
    assert code == 0, out + err
    assert len(asked) == 5 and "length: 8" in out
    assert "did not match" in out + err
    assert all(word not in out + err for word in ("typo-1", "type-1", "right-22"))


def test_three_confirm_mismatches_fail_with_a_fix(confirms_plugin, monkeypatch, capsys):
    tty(monkeypatch)
    pairs = ("a-1", "a-2", "b-1", "b-2", "c-1", "c-2")
    asked = typed(monkeypatch, "out.bin", *pairs)
    code, out, err = run(capsys, "confirms", "seal", "--json")  # --json asks nothing
    assert code == 2 and json.loads(out)["errors"][0]["code"] == "INVALID_PARAMS"
    assert asked == []
    code, out, err = run(capsys, "confirms", "seal")
    assert code == 2, out + err
    assert len(asked) == 7  # the file, then three pairs: never a fourth
    assert "CONFIRM_MISMATCH" in out + err and "hint:" in out + err
    assert "length" not in out  # the operation never ran
    assert all(word not in out + err for word in pairs)


def test_a_confirm_field_given_as_dash_in_a_terminal_is_typed_twice(
    confirms_plugin, monkeypatch, capsys
):
    tty(monkeypatch)
    asked = typed(monkeypatch, "pass-1", "pass-2", "pass-3", "pass-3")
    code, out, err = run(capsys, "confirms", "seal", "--path", "f", "--passphrase", "-")
    assert code == 0, out + err
    assert [how for how, _ in asked] == ["getpass"] * 4 and "length: 6" in out
    assert asked[1][1] == "passphrase (again): "


def test_a_confirm_field_read_from_a_pipe_is_read_once(
    confirms_plugin, no_tty, monkeypatch, capsys
):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("piped-pass\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    asked = typed(monkeypatch)  # any prompt fails: nothing is left to answer
    code, out, err = run(capsys, "confirms", "seal", "--path", "f", "--passphrase", "-")
    assert code == 0, out + err
    assert asked == [] and "length: 10" in out


def test_an_optional_choice_completes_on_tab(capsys):
    def complete(*words):
        code, out, _ = run(capsys, "_complete", *words)
        assert code == 0
        return out.split()

    assert complete("vault", "import", "--on-conflict", "") == ["skip", "rename", "replace"]
    assert complete("vault", "add", "x", "--classification", "c") == ["confidential"]
    with pytest.raises(SystemExit):
        main(["vault", "import", "--help"])
    assert "{skip,rename,replace}" in capsys.readouterr().out


def test_vault_export_and_import_ask_for_the_file_first(acme, monkeypatch, capsys, tmp_path):
    """The file before the passphrase: a terminal asks for what the handler checks first."""
    from debox.vault import portable

    monkeypatch.setattr(portable, "LOG2_N", min(portable.LOG2_N_ACCEPTED))
    tty(monkeypatch)
    out_file = tmp_path / "v.dbxvault"
    asked = typed(monkeypatch, str(out_file), "pass-word-9", "pass-word-9")
    code, out, err = run(capsys, "vault", "export")
    assert code == 0, out + err
    assert [(how, p.split(" ")[0]) for how, p in asked] == [
        ("input", "path"),
        ("getpass", "passphrase"),
        ("getpass", "passphrase"),
    ]
    assert out_file.read_bytes().startswith(b"DBXVAULT")
    asked = typed(monkeypatch, str(out_file), "pass-word-9")
    code, out, err = run(capsys, "vault", "import")
    assert code == 0, out + err
    assert [(how, p.split(" ")[0]) for how, p in asked] == [
        ("input", "path"),
        ("getpass", "passphrase"),  # once: an import's passphrase is not confirmed
    ]


def _failed(report, executor_keys=()):
    from debox.contracts import DispatchResult, Issue, Status

    return DispatchResult(
        "R",
        "x.y",
        Status.FAILED,
        report=report,
        errors=(Issue("BOOM", "it failed", "fix it"),),
        executor_keys=tuple(executor_keys),
    )


def test_a_failed_call_prints_its_own_report_not_the_executors(capsys):
    from debox.cli.render import render

    executor = {"runtime": "py", "installed": "dataset", "ticket_id": "T1"}
    assert render(_failed(executor, executor), as_json=False, fields=[]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "BOOM" in err  # only metadata: nothing on stdout

    report = {"verdicts": [{"rule": "r", "passed": False}], **executor}
    render(_failed(report, executor), as_json=False, fields=[])
    out, _ = capsys.readouterr()
    assert "verdicts" in out or "rule" in out
    assert "ticket_id" not in out and "installed" not in out


def test_a_failed_call_leaves_a_cursors_bookkeeping_off_stdout(capsys):
    from debox.cli.render import render

    # a failed fetch-many: the Dispatcher added `cursor` and `done` to an empty report
    render(_failed({"cursor": "C1", "done": True}), as_json=False, fields=[])
    out, err = capsys.readouterr()
    assert out == "" and "BOOM" in err

    report = {"verdicts": [{"rule": "r", "passed": False}], "cursor": "C1", "done": True}
    render(_failed(report), as_json=False, fields=[])
    out, _ = capsys.readouterr()
    assert "verdicts" in out or "rule" in out
    assert "cursor" not in out and "done" not in out


def test_a_preview_prints_after_the_report_and_joins_the_json(capsys):
    """A handler that `previews` (files.show) has a small table that goes with its report:
    plain output shows the report, a blank line, then the table; --json adds its rows as
    `value`, JSON-safe as a fetch's."""
    import decimal

    import pyarrow as pa

    from debox.cli.render import render
    from debox.contracts import DispatchResult, Status

    result = DispatchResult("R", "x.show", Status.SUCCESS, report={"kind": "csv", "bytes": 9})
    table = pa.table({"amount": pa.array([decimal.Decimal("1.50")], pa.decimal128(5, 2))})
    assert render(result, as_json=False, fields=[], preview=table) == 0
    out, _ = capsys.readouterr()
    assert out == "kind: csv\nbytes: 9\n\namount\n1.50\n"
    render(result, as_json=True, fields=[], preview=table)
    data = json.loads(capsys.readouterr().out)
    assert data["report"] == {"kind": "csv", "bytes": 9} and data["value"] == [{"amount": "1.50"}]
