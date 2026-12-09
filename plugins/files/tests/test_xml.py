"""XML files: records found by a path of element names while streaming, children and
attributes as columns, values as text unless `types` says otherwise, and refusals (unsafe
XML, a repeated child, a path that matches nothing) that never show what is in the file."""

from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
from plugins.files.tests.files_helpers import error, explain, fetch, never_shown, ok, put

from debox.core.errors import ErrorCategory

ORDERS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<orders>\n"
    "  <meta><source>shop</source></meta>\n"
    "  <order><id>1</id><amount>0012.50</amount></order>\n"
    "  <order><id>2</id><amount>3</amount><note>rush</note></order>\n"
    "</orders>\n"
)


def xml(**options):
    return {"xml": options}


def test_xml_plans_xml_feature(s, tmp_path):
    put(s, "in/a.xml", ORDERS)
    for params in (
        {"scope": "raw", "dir": "in", "name": "a.xml"},
        {"scope": "raw", "dir": "in", "name": "*.xml"},
        {"outside": str(tmp_path / "drop.xml")},  # explain never checks it exists
    ):
        report = ok(explain(s, **params, **xml(records="orders/order"))).report
        assert report["features"] == ["files", "files[xml]"], params


def test_a_pattern_mixing_excel_and_xml_is_format_mixed(s):
    """Each needs its own feature and options, so one pattern never reads both."""
    put(s, "mix/feed_1.xml", ORDERS)
    put(s, "mix/feed_2.xlsx", b"PK")  # refused while planning, before it is opened
    for res in (fetch(s, "mix/feed_*"), explain(s, scope="raw", dir="mix", name="feed_*")):
        e = error(res)
        assert e.code == "FORMAT_MIXED"
        assert e.message == "the pattern mix/feed_* matches .xlsx and .xml files"


def test_xml_records_path_reads_rows(s):
    put(s, "o.xml", ORDERS)
    res = ok(fetch(s, "o.xml", **xml(records="orders/order")))
    assert res.value.to_pylist() == [
        {"id": "1", "amount": "0012.50", "note": None},
        {"id": "2", "amount": "3", "note": "rush"},
    ]
    assert res.value.schema == pa.schema(
        [("id", pa.string()), ("amount", pa.string()), ("note", pa.string())]
    )
    assert res.report["format"] == "xml" and res.metrics["rows"] == 2
    assert res.report["options"] == {"records": "orders/order"}  # it has no default
    # types sets a column's type; the rest stay text, as written
    typed = ok(
        fetch(s, "o.xml", **xml(records="/orders/order", types={"amount": "decimal128(10, 2)"}))
    )
    assert typed.value.column("amount").to_pylist() == [Decimal("12.50"), Decimal("3.00")]
    assert typed.value.column("id").to_pylist() == ["1", "2"]


def test_xml_any_depth_records(s):
    put(
        s,
        "d.xml",
        "<feed><day d='1'><order><id>1</id></order></day>"
        "<day d='2'><order><id>2</id></order><order><id>3</id></order></day></feed>",
    )
    for records in ("//order", "//day/order", "feed//order"):
        res = ok(fetch(s, "d.xml", **xml(records=records)))
        assert res.value.column("id").to_pylist() == ["1", "2", "3"], records
    # records do not nest: an <item> inside an <item> is one of its columns
    put(s, "n.xml", "<r><item><name>a</name><item>x</item></item><item><name>b</name></item></r>")
    res = ok(fetch(s, "n.xml", **xml(records="//item")))
    assert res.value.to_pylist() == [{"name": "a", "item": "x"}, {"name": "b", "item": None}]


def test_xml_attributes_become_columns(s):
    put(
        s,
        "a.xml",
        '<orders><order id="7" ccy="EUR"><amount unit="kg">5</amount>'
        "<customer><name>An</name><city>Oslo</city></customer></order>"
        '<order id="8">plain text</order></orders>',
    )
    res = ok(fetch(s, "a.xml", **xml(records="orders/order")))
    assert res.value.column_names == [
        "@id",
        "@ccy",
        "amount",
        "amount/@unit",
        "customer/name",
        "customer/city",
        "#text",
    ]
    assert res.value.to_pylist()[1] == {
        "@id": "8",
        "@ccy": None,
        "amount": None,
        "amount/@unit": None,
        "customer/name": None,
        "customer/city": None,
        "#text": "plain text",
    }


def test_xml_namespaces_ignored(s):
    put(
        s,
        "ns.xml",
        '<o:orders xmlns:o="urn:orders" xmlns="urn:items" xmlns:x="urn:x">'
        '<o:order x:id="1"><item>a</item></o:order>'
        '<o:order x:id="2"><item>b</item></o:order></o:orders>',
    )
    for records in ("orders/order", "o:orders/o:order", "//order"):
        res = ok(fetch(s, "ns.xml", **xml(records=records)))
        assert res.value.to_pylist() == [{"@id": "1", "item": "a"}, {"@id": "2", "item": "b"}]


def test_xml_records_predicate_refused(s):
    put(s, "o.xml", ORDERS)
    params = {"scope": "raw", "name": "o.xml", **xml(records="orders/order[@id='1']")}
    for res in (s.dispatch("files.fetch_all", **params), explain(s, **params)):
        e = error(res)
        assert (e.code, e.category) == ("XML_RECORDS_UNSUPPORTED", ErrorCategory.UNSUPPORTED)
        assert "predicate" in e.message and "orders/order" in e.hint


def test_xml_needs_records(s):
    put(s, "o.xml", ORDERS)
    for res in (fetch(s, "o.xml"), explain(s, scope="raw", name="o.xml")):
        e = error(res)
        assert e.code == "INVALID_PARAMS" and "records" in e.message
        assert "xml={'records': 'orders/order'}" in e.hint


def test_xml_repeated_child_refused_with_hint(s):
    put(
        s,
        "r.xml",
        "<orders><order><id>1</id><line>hunter2</line><line>b</line></order></orders>",
    )
    res = fetch(s, "r.xml", **xml(records="orders/order"))
    e = error(res)
    assert e.code == "XML_REPEATED_ELEMENT"
    assert "r.xml" in e.message and "record 1" in e.message and "<line>" in e.message
    assert "records': 'orders/order/line'" in e.hint
    never_shown(s, res, "hunter2")
    # read one row per line instead
    lines = ok(fetch(s, "r.xml", **xml(records="orders/order/line")))
    assert lines.value.column("#text").to_pylist() == ["hunter2", "b"]


def test_xml_records_not_found_suggests_names(s):
    put(s, "o.xml", ORDERS.replace("rush", "hunter2"))
    res = fetch(s, "o.xml", **xml(records="orders/ordr"))
    e = error(res)
    assert e.code == "RECORD_PATH_NOT_FOUND" and "o.xml" in e.message
    assert "Did you mean `orders/order`?" in e.hint and "`orders/order` (2)" in e.hint
    never_shown(s, res, "hunter2", "shop")
    # a bare name is the root's: the hint points at any depth
    e = error(fetch(s, "o.xml", **xml(records="order")))
    assert "`//order`" in e.hint


def test_xml_with_no_records_yet_reads_no_rows(s):
    """The records' parent is there and empty (a day with no orders): no rows, no error. A
    parent holding other elements is how a typo looks, so that is refused."""
    for empty in ("<orders/>", "<orders>\n</orders>", "<feed><orders/></feed>"):
        put(s, "e.xml", empty)
        res = ok(fetch(s, "e.xml", **xml(records="//orders/order")))
        assert (res.value.num_rows, res.value.num_columns) == (0, 0), empty
    put(s, "m.xml", "<orders><meta>x</meta></orders>")
    e = error(fetch(s, "m.xml", **xml(records="orders/order")))
    assert e.code == "RECORD_PATH_NOT_FOUND" and "`orders/meta`" in e.hint


def test_xml_pattern_reads_every_file_in_the_first_one_s_columns(s):
    put(s, "in/o_1.xml", "<orders><order><id>1</id><n>a</n></order></orders>")
    put(s, "in/o_2.xml", "<orders/>")
    put(s, "in/o_3.xml", "<orders><order><n>c</n><id>3</id></order></orders>")
    res = ok(fetch(s, "in/o_*.xml", add_file_column="_file", **xml(records="orders/order")))
    assert res.value.to_pylist() == [
        {"id": "1", "n": "a", "_file": "in/o_1.xml"},
        {"id": "3", "n": "c", "_file": "in/o_3.xml"},
    ]
    put(s, "in/o_4.xml", "<orders><order><id>4</id><secret>hunter2</secret></order></orders>")
    res = fetch(s, "in/o_*.xml", **xml(records="orders/order"))
    e = error(res)
    assert e.code == "SCHEMA_MISMATCH" and "in/o_4.xml" in e.message and "`secret`" in e.message
    never_shown(s, res, "hunter2")


def test_xml_entity_expansion_refused(s):
    lol = (
        '<?xml version="1.0"?>\n<!DOCTYPE lolz [\n <!ENTITY lol "hunter2">\n'
        + "".join(
            f' <!ENTITY lol{i} "{f"&lol{i - 1};" * 10 if i > 1 else "&lol;" * 10}">\n'
            for i in range(1, 10)
        )
        + "]>\n<orders><order><id>&lol9;</id></order></orders>\n"
    )
    put(s, "lol.xml", lol)
    res = fetch(s, "lol.xml", **xml(records="orders/order"))
    e = error(res)
    assert (e.code, e.category) == ("XML_UNSAFE", ErrorCategory.INVALID_INPUT)
    assert "lol.xml" in e.message and e.hint
    never_shown(s, res, "hunter2", "lolz")
    # an outside entity is never fetched either
    put(
        s,
        "ext.xml",
        '<?xml version="1.0"?><!DOCTYPE o [<!ENTITY x SYSTEM "file:///etc/hunter3">]>'
        "<orders><order><id>&x;</id></order></orders>",
    )
    res = fetch(s, "ext.xml", **xml(records="orders/order"))
    assert error(res).code == "XML_UNSAFE"
    never_shown(s, res, "hunter3")


def test_xml_errors_never_show_a_value(s):
    put(s, "c.xml", "<orders><order><n>1</n></order><order><n>hunter2</n></order></orders>")
    res = fetch(s, "c.xml", **xml(records="orders/order", types={"n": "int64"}))
    e = error(res)
    assert e.code == "XML_CAST_FAILED" and "record 2" in e.message and "`n`" in e.message
    never_shown(s, res, "hunter2")
    put(s, "bad.xml", "<orders><order><n>hunter2</n></order><order></orders>")
    res = fetch(s, "bad.xml", **xml(records="orders/order"))
    e = error(res)
    assert e.code == "XML_UNREADABLE" and "line 1" in e.message
    never_shown(s, res, "hunter2")
    res = fetch(s, "c.xml", **xml(records="orders/order", types={"m": "int64"}))
    e = error(res)
    assert e.code == "COLUMN_NOT_FOUND" and e.hint == "The file has 1 column."


def test_xml_nested_too_deep_is_refused(s):
    """Elements nested deeper than data ever is are refused before a row: matching `records`
    and making a record's columns cost time and stack for each level."""
    deep = "<a>" * 300 + "<order><id>hunter2</id></order>" + "</a>" * 300
    put(s, "deep.xml", deep)
    for records in ("//order", "//a//a//order"):
        res = fetch(s, "deep.xml", **xml(records=records))
        e = error(res)
        assert (e.code, e.category) == ("XML_TOO_DEEP", ErrorCategory.INVALID_INPUT)
        assert "deep.xml" in e.message and "256" in e.message and e.hint
        never_shown(s, res, "hunter2")
    # as deep as allowed reads, whatever the path
    put(s, "ok.xml", "<a>" * 250 + "<order><id>1</id></order>" + "</a>" * 250)
    for records in ("//order", "//a//a/order", "a//a//order"):
        res = ok(fetch(s, "ok.xml", **xml(records=records)))
        assert res.value.to_pylist() == [{"id": "1"}], records


def test_xml_in_an_encoding_the_parser_does_not_read_is_refused(s):
    """The parser reads UTF-8, UTF-16 and single-byte encodings; a multi-byte one (Shift_JIS,
    EUC-KR) or a name it does not know is refused, naming the encoding the file declares."""
    for name, encoding, data in (
        ("sjis.xml", "Shift_JIS", "日本".encode("shift_jis")),
        ("kr.xml", "EUC-KR", "한".encode("euc-kr")),
        ("bogus.xml", "x-bogus-enc", b"hunter2"),
    ):
        put(
            s,
            name,
            f'<?xml version="1.0" encoding="{encoding}"?><orders><order><id>'.encode()
            + data
            + b"</id></order></orders>",
        )
        res = fetch(s, name, **xml(records="orders/order"))
        e = error(res)
        assert (e.code, e.category) == ("XML_ENCODING_UNSUPPORTED", ErrorCategory.INVALID_INPUT)
        assert name in e.message and encoding in e.message, e.message
        assert e.hint == "Save the file as UTF-8, then read it again."
        never_shown(s, res, "hunter2")
    # single-byte encodings and UTF-16 are read
    put(
        s,
        "euro.xml",
        '<?xml version="1.0" encoding="windows-1252"?><o><r>€</r></o>'.encode("cp1252"),
    )
    assert ok(fetch(s, "euro.xml", **xml(records="o/r"))).value.to_pylist() == [{"#text": "€"}]
    put(s, "u16.xml", '<?xml version="1.0" encoding="UTF-16"?><o><r>é</r></o>'.encode("utf-16"))
    assert ok(fetch(s, "u16.xml", **xml(records="o/r"))).value.to_pylist() == [{"#text": "é"}]


def test_xml_records_with_nothing_in_them_are_left_out_with_a_warning(s):
    """A record with no attribute, child or text has no value to read: it is not a row, and
    XML_RECORDS_EMPTY counts them rather than losing them silently."""
    put(s, "e.xml", "<orders><order/><order/><order></order></orders>")
    res = ok(fetch(s, "e.xml", **xml(records="orders/order")))
    assert res.value.num_rows == 0
    (empty,) = [w for w in res.warnings if w.code == "XML_RECORDS_EMPTY"]
    assert "3 records" in empty.message and "e.xml" in empty.message and "<order>" in empty.message
    put(s, "some.xml", "<orders><order><id>1</id></order><order/><order> </order></orders>")
    res = ok(fetch(s, "some.xml", **xml(records="orders/order")))
    assert res.value.to_pylist() == [{"id": "1"}]
    (empty,) = [w for w in res.warnings if w.code == "XML_RECORDS_EMPTY"]
    assert "2 records" in empty.message and "record 2" in empty.message
    # an element with nothing in it inside a record is a null, not an empty record
    put(s, "nulls.xml", "<orders><order><id/></order></orders>")
    res = ok(fetch(s, "nulls.xml", **xml(records="orders/order")))
    assert res.value.to_pylist() == [{"id": None}] and res.warnings == ()


def test_xml_repeated_element_is_refused_as_it_starts(s):
    """The refusal comes at the repeat's start, not when its record ends: `records` naming the
    root (the list, not the item) fails at once rather than holding the whole document. The
    files break right after the second repeat: a reader that went on would meet the break."""
    broken = "<<<" + "x" * 50_000  # past the parser's first read
    put(s, "root.xml", "<orders><order><id>1</id></order><order><id>2</id></order>" + broken)
    res = fetch(s, "root.xml", **xml(records="orders"))
    e = error(res)
    assert e.code == "XML_REPEATED_ELEMENT" and "<order>" in e.message, e.message
    assert "records': 'orders/order'" in e.hint
    put(s, "deep.xml", "<r><item><c><p>hunter2</p><p>b</p>" + broken)
    res = fetch(s, "deep.xml", **xml(records="//item"))
    e = error(res)
    assert e.code == "XML_REPEATED_ELEMENT" and "`c/p`" in e.message
    assert "records': '//item/c/p'" in e.hint
    never_shown(s, res, "hunter2")
