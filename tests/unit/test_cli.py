import json
import subprocess
import sys

import pytest

from debox import __version__
from debox.cli import main
from debox.contracts import ErrorCategory
from debox.runtime import Dispatcher, Handler, HandlerError, Outcome


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_command_prints_help_to_stderr(capsys):
    assert main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: debox" in captured.err


def test_operations_goes_through_dispatcher(capsys):
    assert main(["operations"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "system.operations" in report["operations"]
    assert report["handlers"] == {"system.operations": "busy"}


def test_json_flag_prints_execution_result(capsys):
    assert main(["--json", "operations"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tool"] == "system.operations"
    assert result["status"] == "success"
    assert result["schema_version"] == 1


def test_cli_shuts_dispatcher_down_and_uses_result_exit_code(capsys):
    created = []

    class Denied(Handler):
        name = "system.operations"

        def on_handle(self, request):
            raise HandlerError(ErrorCategory.PERMISSION, "NO_GRANT", "denied")

    def factory():
        d = Dispatcher()
        d.register_handler(Denied)
        created.append(d)
        return d

    assert main(["operations"], dispatcher_factory=factory) == 3
    assert created[0].closed
    assert "error: NO_GRANT: denied" in capsys.readouterr().err


def test_cli_ctrl_c_exits_130_after_shutdown(capsys):
    stopped = []

    class Interrupted(Handler):
        name = "system.operations"

        def on_handle(self, request):
            raise KeyboardInterrupt

        def on_shutdown(self):
            stopped.append(True)

    def factory():
        d = Dispatcher()
        d.register_handler(Interrupted)
        return d

    assert main(["operations"], dispatcher_factory=factory) == 130
    assert stopped == [True]


def test_module_entry_point():
    proc = subprocess.run(
        [sys.executable, "-m", "debox.cli", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.startswith("debox ")


def test_outcome_default_is_success():
    assert Outcome().status.value == "success"


def test_ctrl_c_with_json_prints_a_cancelled_result(capsys):
    class Interrupted(Handler):
        name = "system.operations"

        def on_handle(self, request):
            raise KeyboardInterrupt

    def factory():
        d = Dispatcher()
        d.register_handler(Interrupted)
        return d

    assert main(["--json", "operations"], dispatcher_factory=factory) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert result["errors"][0] == {
        "code": "CANCELLED",
        "message": "interrupted by the user",
        "category": "execution",
    }
