from debox.modules.database.types.oracle.permissions import (
    DENIED,
    SUPPORTED,
    UNVERIFIED,
    ObjectRef,
    collect_permissions,
)


def by_target(report, capability):
    return {o.target: o for o in report.observations if o.capability == capability}


def test_reader_gets_access_through_its_role(connect):
    report = collect_permissions(
        connect("reader"),
        tables=[
            ObjectRef.parse("debox_owner.customers"),
            ObjectRef.parse("debox_owner.transactions"),
        ],
        routines=[ObjectRef.parse("debox_owner.banking_api")],
    )

    assert report.identity["session_user"] == "DEBOX_READER"
    assert [r["role"] for r in report.roles] == ["DEBOX_READ_ROLE"]
    assert report.session_roles == ["DEBOX_READ_ROLE"]
    assert report.session_privileges == ["CREATE SESSION"]
    role_grants = {
        (p["object"], p["privilege"])
        for p in report.object_privileges
        if p["source"] == "role:DEBOX_READ_ROLE"
    }
    assert ("CUSTOMERS", "SELECT") in role_grants
    assert ("TRANSACTIONS", "SELECT") not in role_grants

    tables = by_target(report, "select_table")
    assert tables["DEBOX_OWNER.CUSTOMERS"].status == SUPPORTED
    assert tables["DEBOX_OWNER.TRANSACTIONS"].status == DENIED
    assert tables["DEBOX_OWNER.TRANSACTIONS"].error.code == "ORA-00942"
    assert by_target(report, "execute_routine")["DEBOX_OWNER.BANKING_API"].status == SUPPORTED

    assert report.missing == [
        {"type": "object", "privilege": "SELECT", "object": "DEBOX_OWNER.TRANSACTIONS"}
    ]
    assert report.proposed_grants == [
        'GRANT SELECT ON "DEBOX_OWNER"."TRANSACTIONS" TO "DEBOX_READER";'
    ]
    assert report.collection_errors == []


def test_denied_views_do_not_hide_other_observations(connect):
    report = collect_permissions(connect("minimal"))

    views = by_target(report, "metadata_view")
    assert views["ALL_TABLES"].status == SUPPORTED
    assert views["DBA_USERS"].status == DENIED
    assert by_target(report, "monitoring_view")["V$SESSION"].status == DENIED
    assert report.counts()[SUPPORTED] > 0 and report.counts()[DENIED] > 0
    ddl = next(o for o in report.observations if o.capability == "ddl_export")
    assert ddl.status == UNVERIFIED  # owns no table and none supplied


def test_owner_declares_ddl_and_can_export_it(connect):
    report = collect_permissions(
        connect("owner"), required_privileges=["CREATE TABLE", "CREATE ANY TABLE"]
    )

    declared = {o.capability: o for o in report.observations if o.method == "declared"}
    assert declared["create_table"].status == UNVERIFIED  # granted, never exercised
    assert declared["alter_any_table"].status == DENIED
    ddl = next(o for o in report.observations if o.capability == "ddl_export")
    assert ddl.status == SUPPORTED
    assert report.missing == [{"type": "system", "privilege": "CREATE ANY TABLE"}]
    assert report.proposed_grants == ['GRANT CREATE ANY TABLE TO "DEBOX_OWNER";']


def test_report_does_not_change_the_database(connect):
    owner = connect("owner")

    def snapshot():
        with owner.cursor() as cur:
            cur.execute(
                "SELECT object_name, object_type, last_ddl_time FROM user_objects ORDER BY 1, 2"
            )
            return cur.fetchall()

    before = snapshot()
    collect_permissions(connect("reader"), tables=[ObjectRef.parse("debox_owner.customers")])
    assert snapshot() == before
