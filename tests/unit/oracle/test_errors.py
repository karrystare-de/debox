from debox.modules.database.types.oracle import errors


class FakeDatabaseError(Exception):
    pass


def test_known_codes_are_classified():
    d = errors.diagnose(
        FakeDatabaseError("ORA-01017: invalid credential or not authorized; logon denied")
    )
    assert (d.code, d.category) == ("ORA-01017", errors.AUTHENTICATION)
    assert (
        errors.diagnose(FakeDatabaseError("ORA-01045: user X lacks CREATE SESSION")).category
        == errors.PERMISSION
    )
    assert (
        errors.diagnose(FakeDatabaseError("ORA-00942: table or view does not exist")).category
        == errors.PERMISSION
    )


def test_server_code_wins_over_wrapping_driver_code():
    exc = FakeDatabaseError(
        "DPY-6005: cannot connect to database (CONNECTION_ID=abc).\n"
        'DPY-6001: Service "NOPE" is not registered with the listener\n'
        "ORA-12514: listener does not currently know of service"
    )
    d = errors.diagnose(exc)
    assert (d.code, d.category) == ("ORA-12514", errors.CONFIGURATION)
    assert d.message.startswith("DPY-6005")


def test_network_exceptions_and_unknown_errors():
    assert (
        errors.diagnose(ConnectionRefusedError("[Errno 111] Connection refused")).category
        == errors.NETWORK
    )
    assert errors.diagnose(TimeoutError("timed out")).category == errors.NETWORK
    d = errors.diagnose(FakeDatabaseError("ORA-00600: internal error"))
    assert (d.code, d.category) == ("ORA-00600", errors.EXECUTION)


def test_password_is_scrubbed_from_messages():
    d = errors.diagnose(FakeDatabaseError("login failed for scott/hunter2@db"), password="hunter2")
    assert "hunter2" not in d.message
    assert "***" in d.message
