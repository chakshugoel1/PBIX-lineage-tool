"""Tests for measure usage detection (synthetic PBIX files only)."""
import io
import json
import zipfile

from openpyxl import load_workbook

from model_change_impact import baseline_estimation, measure_usage, snapshot


def _measure_ref(name, entity="_M", **source):
    return {"Measure": {"Expression": {"SourceRef": {"Entity": entity, **source}}, "Property": name}}


def _formatting(card, name):
    return {card: [{"properties": {"value": {"expr": _measure_ref(name)}}}]}


def _pbix(parts):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in parts.items():
            data = content if isinstance(content, bytes) else json.dumps(content).encode("utf-8")
            zf.writestr(name, data)
    buffer.seek(0)
    return buffer


def _pbir():
    root = "Report/definition/"
    return _pbix({
        f"{root}pages/pages.json": {"pageOrder": ["p1"]},
        f"{root}report.json": {"filterConfig": {"filters": [{"field": _measure_ref("In report filter")}]}},
        f"{root}pages/p1/page.json": {
            "displayName": "Overview",
            "filterConfig": {"filters": [{"field": _measure_ref("In page filter")}]},
        },
        f"{root}pages/p1/visuals/v1/visual.json": {
            "visual": {
                "visualType": "card",
                "query": {
                    "queryState": {
                        "Values": {"projections": [{"field": _measure_ref("In visual")}]},
                        "Tooltips": {"projections": [{"field": _measure_ref("In tooltip")}]},
                    },
                    "sortDefinition": {"sort": [{"field": _measure_ref("In sort")}]},
                },
                "objects": {**_formatting("fill", "As colour"), **_formatting("text", "As button text")},
                "visualContainerObjects": {
                    **_formatting("title", "As title"), **_formatting("visualLink", "As link")},
            },
            # Filters name their table by alias, not by entity.
            "filterConfig": {"filters": [{"filter": {
                "From": [{"Name": "_", "Entity": "_M"}],
                "Where": [{"Condition": {"Measure": {
                    "Expression": {"SourceRef": {"Source": "_"}}, "Property": "In visual filter"}}}],
            }}]},
        },
        f"{root}bookmarks/b1.bookmark.json": {"explorationState": [
            _measure_ref("In bookmark"), _measure_ref("In visual")]},
        f"{root}reportExtensions.json": {"entities": [{"name": "_M", "measures": [
            {"name": "Local", "expression": "[In report measure] + 1"}]}]},
    })


def _snapshot(measures, other_dax=(), calculated=None, unread=()):
    columns = [{"name": "Amount", "is_calculated": False}]
    if calculated:
        columns.append({"name": "Calc", "is_calculated": True, "expression": calculated})
    return {
        "source_file": "x.pbix", "relationships": [],
        "tables": {"Sales": {"columns": columns}},
        "measures": {"_M": {name: {"expression": dax} for name, dax in measures.items()}},
        "other_dax": list(other_dax), "other_dax_unread": list(unread),
    }


def _refs(*items, fmt="pbir"):
    return {"format": fmt, "references": [
        measure_usage._reference(name, usage) for name, usage in items]}


def _statuses(snap, refs):
    return {row["Measure"]: row["Status"] for row in measure_usage.analyze_measure_usage(snap, refs)}


def test_pbir_references_cover_every_kind_of_use():
    found = measure_usage.collect_measure_references(_pbir())

    usage = {ref["measure"]: ref["usage"] for ref in found["references"]
             if "measure" in ref and ref["usage"] != "Bookmark"}
    assert usage == {
        "In report filter": "Report filter", "In page filter": "Page filter",
        "In visual": "Visual field", "In tooltip": "Tooltip", "In sort": "Sort order",
        "As colour": "Formatting (fill)", "As button text": "Button text",
        "As title": "Title", "As link": "Button or link action",
        "In visual filter": "Visual filter",
    }
    assert {ref["measure"] for ref in found["references"] if ref["usage"] == "Bookmark"} == {
        "In bookmark", "In visual"}


def test_every_status_from_a_whole_report():
    names = ["In report filter", "In page filter", "In visual", "In tooltip", "In sort",
             "As colour", "As button text", "As title", "As link", "In visual filter"]
    snap = _snapshot({
        **{name: "1" for name in names},
        "In visual": "[Middle] * 2", "Middle": "[Deep]", "Deep": "SUM(Sales[Amount])",
        "In report measure": "1", "In bookmark": "[Bookmark helper]", "Bookmark helper": "1",
        "Dead": "[Dead helper]", "Dead helper": "1",
    })

    result = _statuses(snap, measure_usage.collect_measure_references(_pbir()))

    assert all(result[name] == "Used directly" for name in names + ["In report measure"])
    assert result["Middle"] == result["Deep"] == "Used indirectly"
    assert result["In bookmark"] == result["Bookmark helper"] == "Only in a bookmark"
    assert result["Dead"] == "Not used"
    assert result["Dead helper"] == "Only feeds unused measures"


def test_legacy_layout_reads_nested_json_strings():
    config = {
        "singleVisual": {
            "visualType": "card",
            "prototypeQuery": {"From": [{"Name": "m", "Entity": "_M"}], "Select": [
                {"Measure": {"Expression": {"SourceRef": {"Source": "m"}}, "Property": "Shown"}}]},
            "objects": _formatting("labels", "Coloured"),
            "vcObjects": _formatting("title", "Titled"),
        },
    }
    layout = {
        "filters": json.dumps([{"expression": _measure_ref("Filtered")}]),
        "config": json.dumps({"bookmarks": [{"state": _measure_ref("Bookmarked")}]}),
        "sections": [{"name": "s", "displayName": "S", "visualContainers": [
            {"config": json.dumps(config), "filters": "[]"}]}],
    }
    pbix = _pbix({"Report/Layout": json.dumps(layout).encode("utf-16-le")})

    found = measure_usage.collect_measure_references(pbix)

    assert {ref["measure"]: ref["usage"] for ref in found["references"]} == {
        "Shown": "Visual field", "Coloured": "Formatting (labels)", "Titled": "Title",
        "Filtered": "Report filter", "Bookmarked": "Bookmark",
    }
    row = measure_usage.analyze_measure_usage(_snapshot({"Other": "1"}), found)[0]
    assert "older Power BI layout" in row["Note"]


def test_model_uses_outside_measures_count():
    snap = _snapshot(
        {"By column": "1", "By field parameter": "1", "By security": "1", "Unused": "1"},
        calculated="[By column] + 1",
        other_dax=[
            {"source": "Calculated table Picker", "owner_measure": None,
             "expression": "{(\"Label\", NAMEOF('_M'[By field parameter]), 0)}"},
            {"source": "Row-level security on Sales", "owner_measure": None,
             "expression": "[By security] = 1"},
        ])

    rows = {row["Measure"]: row for row in measure_usage.analyze_measure_usage(snap, _refs())}

    assert rows["By column"]["Where Used"] == "Calculated column Sales[Calc]"
    assert rows["By field parameter"]["Where Used"] == "Calculated table Picker"
    assert rows["By security"]["Status"] == "Used indirectly"
    assert rows["Unused"]["Status"] == "Not used"


def test_owned_dax_counts_only_when_its_measure_is_used():
    snap = _snapshot(
        {"Shown": "1", "Shown format": "1", "Hidden": "1", "Hidden format": "1"},
        other_dax=[
            {"source": "Dynamic format Shown", "owner_measure": "Shown", "expression": "[Shown format]"},
            {"source": "Dynamic format Hidden", "owner_measure": "Hidden", "expression": "[Hidden format]"},
        ])

    result = _statuses(snap, _refs(("Shown", "Visual field")))

    assert result["Shown format"] == "Used indirectly"
    assert result["Hidden format"] == "Only feeds unused measures"


def test_dax_scan_ignores_comments_and_text_and_respects_names():
    by_name = {name.casefold(): ("_M", name) for name in ("A", "B", "C", "D]x", "Amount", "E")}
    columns = {"sales": {"amount"}, "o'brien -- co": {"e"}}

    def scan(dax):
        return {name for _, name in measure_usage.find_measures_in_dax(dax, by_name, columns)}

    assert scan("[a] // [B]\n-- [B]\n/* [B]\n[C] */ + [C]") == {"A", "C"}
    assert scan('"see [B] // " & [A]') == {"A"}
    assert scan("Sales[Amount] + '_M'[C]") == {"C"}
    assert scan("SUM('Sales'[Amount]) + [Amount]") == {"Amount"}
    assert scan("[D]]x]") == {"D]x"}
    assert scan("'O''Brien -- Co'[E] + [A]") == {"A"}


def test_circular_unused_measures_are_not_reported_as_used():
    result = _statuses(_snapshot({"X": "[Y]", "Y": "[X]", "Self": "[Self]"}), _refs())
    assert result == {
        "X": "Only feeds unused measures", "Y": "Only feeds unused measures", "Self": "Not used"}


def test_unread_model_parts_are_disclosed():
    row = measure_usage.analyze_measure_usage(
        _snapshot({"X": "1"}, unread=["Row-level security on"]), _refs())[0]
    assert "Could not read: Row-level security on" in row["Note"]


def test_snapshot_separates_missing_tables_from_read_failures():
    class Model:  # every other source is missing, so unreadable
        @property
        def tmschema_functions(self):
            raise RuntimeError("no such table: Function")

    entries, unread = snapshot._build_other_dax(Model())

    assert entries == []
    assert "Row-level security on" in unread
    assert "DAX function" not in unread


def test_workbook_gets_measure_usage_sheet(tmp_path):
    snap = _snapshot({"Shown": "[Helper]", "Helper": "=1", "Dead": "1"})
    snap["tables"]["Sales"]["columns"][0]["expression"] = None
    layout = {"format": "pbir", "pages": []}
    path = tmp_path / "baseline.xlsx"

    summary = baseline_estimation.build_report(
        snap, layout, str(path), measure_references=_refs(("Shown", "Visual field")))
    sheet = load_workbook(path)["Measure Usage"]
    rows = list(sheet.iter_rows(min_row=2, values_only=True))

    assert [cell.value for cell in sheet[1]] == measure_usage.HEADERS
    assert [(row[0], row[2]) for row in rows] == [
        ("Dead", "Not used"), ("Helper", "Used indirectly"), ("Shown", "Used directly")]
    assert rows[1][8] == " =1"
    assert summary["measure_usage"]["Not used"] == 1
