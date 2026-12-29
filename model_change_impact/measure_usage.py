"""
measure_usage.py

Work out which measures a PBIX report actually uses.

1. `collect_measure_references()` finds every measure the report definition
   refers to: visual fields, tooltips, sorting, report/page/visual filters,
   colours, titles, button text and links, and bookmarks.
2. `analyze_measure_usage()` adds the uses inside the model (calculated
   columns, calculated tables including field parameters, row-level security,
   calculation groups, DAX functions), follows measure-to-measure references
   from there, and gives every measure exactly one status.

"Not used" means "nothing in this file refers to it". Other reports or Excel
files connected to the same model cannot be seen from here.
"""
import json
import re
import zipfile

from model_change_impact import report_layout as layout_parser

STATUS_NOT_USED = "Not used"
STATUS_FEEDS_UNUSED = "Only feeds unused measures"
STATUS_BOOKMARK = "Only in a bookmark"
STATUS_INDIRECT = "Used indirectly"
STATUS_DIRECT = "Used directly"
# Display order: the measures worth reviewing come first.
STATUS_ORDER = (
    STATUS_NOT_USED, STATUS_FEEDS_UNUSED, STATUS_BOOKMARK, STATUS_INDIRECT, STATUS_DIRECT,
)

HEADERS = [
    "Measure", "Table", "Status", "Where Used", "Places Used",
    "Called By Measures", "Calls Measures", "Hidden", "Definition", "Note",
]

BOOKMARK_USAGE = "Bookmark"
_MAX_PLACES_LISTED = 15
_DEFINITION_PREFIX = "Report/definition/"
_REPORT_EXTENSIONS_PART = "Report/definition/reportExtensions.json"

_CHECK_NOTE = (
    "Nothing in this file refers to it. Check other reports or Excel files "
    "connected to this model before deleting."
)
_BOOKMARK_NOTE = "Only saved bookmarks refer to it. Check by hand before deleting."
_LEGACY_NOTE = (
    "This report uses the older Power BI layout, which may be read less "
    "completely. Confirm in Power BI Desktop."
)

# One token per alternative, so comment markers and brackets inside quoted
# table names, [names], or text strings are never misread.
_DAX_TOKEN_RE = re.compile(
    r"""(?P<comment>//[^\r\n]*|--[^\r\n]*|/\*.*?(?:\*/|\Z))"""
    r"""|(?P<string>"(?:[^"]|"")*(?:"|\Z))"""
    r"""|(?P<ref>(?:'(?P<quoted>(?:[^']|'')+)'|(?P<plain>[^\W\d]\w*))?\[(?P<name>(?:[^\]]|\]\])+)\])"""
    r"""|'(?:[^']|'')*'""",
    re.DOTALL,
)


# ---------------------------------------------------------------------------
# Report side
# ---------------------------------------------------------------------------

def collect_measure_references(pbix_path):
    """Return `{"format": ..., "references": [...]}` for one PBIX.

    Each reference is `{"measure", "usage", "page_id", "visual_id"}`, or
    `{"expression", ...}` for a report-level measure whose DAX still has to
    be scanned for model measures."""
    with zipfile.ZipFile(pbix_path) as zf:
        names = set(zf.namelist())
        if layout_parser.PBIR_PAGES_INDEX in names:
            return {"format": "pbir", "references": _dedupe(_pbir_references(zf, names))}
        if layout_parser.LEGACY_LAYOUT_PART in names:
            layout = layout_parser._read_json_legacy(zf, layout_parser.LEGACY_LAYOUT_PART)
            return {"format": "legacy_layout", "references": _dedupe(_legacy_references(layout))}
    raise ValueError("No report layout found in this PBIX, so measure usage cannot be checked.")


def _dedupe(references):
    return [dict(item) for item in dict.fromkeys(tuple(ref.items()) for ref in references)]


def _reference(measure, usage, page_id=None, visual_id=None):
    return {"measure": measure, "usage": usage, "page_id": page_id, "visual_id": visual_id}


def _walk_measures(node, path=()):
    """Yield `(path, measure_name)` for every measure reference below `node`."""
    if isinstance(node, dict):
        measure = node.get("Measure")
        if isinstance(measure, dict) and measure.get("Property"):
            source = (measure.get("Expression") or {}).get("SourceRef") or {}
            # "extension" measures live in the report, not in the model.
            if source.get("Schema") != "extension":
                yield path, measure["Property"]
        for key, value in node.items():
            yield from _walk_measures(value, path + (key,))
    elif isinstance(node, list):
        for item in node:
            yield from _walk_measures(item, path)


def _objects_usage(path):
    """Name a formatting use from the path below objects/visualContainerObjects."""
    card = path[0] if path else ""
    if card.casefold() in ("title", "subtitle"):
        return "Title"
    if card == "visualLink":
        return "Button or link action"
    if card == "text":
        return "Button text"
    return f"Formatting ({card})" if card else "Formatting"


def _visual_usage(path):
    if path[:1] == ("filterConfig",):
        return "Visual filter"
    if path[:3] == ("visual", "query", "queryState"):
        return "Tooltip" if "tooltip" in path[3:4][0].casefold() else "Visual field"
    if path[:3] == ("visual", "query", "sortDefinition"):
        return "Sort order"
    if path[:2] in (("visual", "objects"), ("visual", "visualContainerObjects")):
        return _objects_usage(path[2:])
    return "Visual setting"


def _pbir_references(zf, names):
    pages_prefix = f"{_DEFINITION_PREFIX}pages/"
    for name in sorted(names):
        if not (name.startswith(_DEFINITION_PREFIX) and name.endswith(".json")):
            continue
        content = layout_parser._read_json(zf, name)
        if name == _REPORT_EXTENSIONS_PART:
            yield from _extension_references(content)
            continue
        if name.startswith(f"{_DEFINITION_PREFIX}bookmarks/"):
            for _, measure in _walk_measures(content):
                yield _reference(measure, BOOKMARK_USAGE)
            continue
        page_id = visual_id = None
        if name.startswith(pages_prefix):
            parts = name[len(pages_prefix):].split("/")
            if len(parts) > 1:
                page_id = parts[0]
            if len(parts) > 3 and parts[1] == "visuals":
                visual_id = parts[2]
        for path, measure in _walk_measures(content):
            if visual_id:
                usage = _visual_usage(path)
            else:
                scope = "Page" if page_id else "Report"
                usage = f"{scope} filter" if path[:1] == ("filterConfig",) else f"{scope} formatting"
            yield _reference(measure, usage, page_id, visual_id)


def _extension_references(content):
    for entity in content.get("entities") or []:
        for measure in entity.get("measures") or []:
            if measure.get("expression"):
                yield {
                    "expression": measure["expression"],
                    "usage": f"Report-level measure [{measure.get('name')}]",
                    "page_id": None, "visual_id": None,
                }


def _legacy_references(layout):
    loads = layout_parser._loads_jsonish
    for _, measure in _walk_measures(loads(layout.get("filters"), [])):
        yield _reference(measure, "Report filter")
    report_config = loads(layout.get("config"), {})
    for key, value in report_config.items():
        usage = BOOKMARK_USAGE if key == "bookmarks" else "Report formatting"
        for _, measure in _walk_measures(value):
            yield _reference(measure, usage)

    for order, section in enumerate(layout.get("sections", [])):
        page_id = section.get("name", str(order))
        for _, measure in _walk_measures(loads(section.get("filters"), [])):
            yield _reference(measure, "Page filter", page_id)
        for _, measure in _walk_measures(loads(section.get("config"), {})):
            yield _reference(measure, "Page formatting", page_id)
        for visual_order, container in enumerate(section.get("visualContainers", [])):
            visual_id = container.get("name") or f"legacy:{page_id}:{visual_order}"
            for _, measure in _walk_measures(loads(container.get("filters"), [])):
                yield _reference(measure, "Visual filter", page_id, visual_id)
            for path, measure in _walk_measures(loads(container.get("config"), {})):
                usage = "Visual setting"
                for marker in ("objects", "vcObjects"):
                    if marker in path:
                        usage = _objects_usage(path[path.index(marker) + 1:])
                        break
                else:
                    if "prototypeQuery" in path:
                        usage = "Sort order" if "OrderBy" in path else "Visual field"
                yield _reference(measure, usage, page_id, visual_id)


# ---------------------------------------------------------------------------
# Model side
# ---------------------------------------------------------------------------

def find_measures_in_dax(expression, measures_by_name, columns_by_table):
    """Return the `(table, name)` measure keys a DAX expression refers to.
    Comments and text strings are ignored. DAX names are case-insensitive and
    a measure name is unique within a model."""
    found = set()
    for match in _DAX_TOKEN_RE.finditer(expression or ""):
        if not match.group("ref"):
            continue
        name = match.group("name").replace("]]", "]").casefold()
        table = (match.group("quoted") or match.group("plain") or "").replace("''", "'").casefold()
        if table and name in columns_by_table.get(table, ()):
            continue  # Table[Column], even when a measure elsewhere shares the name
        if name in measures_by_name:
            found.add(measures_by_name[name])
    return found


def _follow(seeds, calls):
    reached = set(seeds)
    queue = list(reached)
    while queue:
        for target in calls.get(queue.pop(), ()):
            if target not in reached:
                reached.add(target)
                queue.append(target)
    return reached


def analyze_measure_usage(snapshot, measure_references, report_layout=None):
    """Return one row (keyed by `HEADERS`) per model measure, the measures
    that need review first."""
    measures = {
        (table, name): details
        for table, items in snapshot.get("measures", {}).items()
        for name, details in items.items()
    }
    by_name = {name.casefold(): (table, name) for table, name in measures}
    columns = {
        table.casefold(): {column["name"].casefold() for column in details.get("columns", [])}
        for table, details in snapshot.get("tables", {}).items()
    }

    def scan(expression):
        return find_measures_in_dax(expression, by_name, columns)

    calls = {key: scan(details.get("expression")) for key, details in measures.items()}
    report_places, model_places, bookmarked = {}, {}, set()

    for entry in snapshot.get("other_dax", []):
        owner = by_name.get(str(entry.get("owner_measure") or "").casefold())
        for key in scan(entry.get("expression")):
            if owner:
                # A KPI target or dynamic format matters only if its measure does.
                calls[owner].add(key)
            else:
                model_places.setdefault(key, []).append(entry["source"])
    for table, details in snapshot.get("tables", {}).items():
        for column in details.get("columns", []):
            if column.get("is_calculated"):
                for key in scan(column.get("expression")):
                    model_places.setdefault(key, []).append(
                        f"Calculated column {table}[{column['name']}]")
    for key, targets in calls.items():
        targets.discard(key)

    labels = _layout_labels(report_layout)
    for ref in measure_references["references"]:
        if "expression" in ref:
            keys = scan(ref["expression"])
        else:
            key = by_name.get(ref["measure"].casefold())
            keys = {key} if key else set()
        for key in keys:
            if ref["usage"] == BOOKMARK_USAGE:
                bookmarked.add(key)
            else:
                report_places.setdefault(key, []).append(_describe_place(ref, labels))

    used = _follow(set(report_places) | set(model_places), calls)
    bookmark_only = _follow(bookmarked, calls) - used
    callers = {}
    for source, targets in calls.items():
        for target in targets:
            callers.setdefault(target, set()).add(source)

    warnings = []
    if measure_references.get("format") == "legacy_layout":
        warnings.append(_LEGACY_NOTE)
    if snapshot.get("other_dax_unread"):
        warnings.append(
            f"Could not read: {', '.join(snapshot['other_dax_unread'])}. A use there would be missed.")
    rows = []
    for key, details in measures.items():
        called_by = callers.get(key, set())
        places = report_places.get(key, []) + model_places.get(key, [])
        note = ""
        if key in report_places:
            status = STATUS_DIRECT
        elif key in used:
            status = STATUS_INDIRECT
        elif key in bookmark_only:
            status, note = STATUS_BOOKMARK, _BOOKMARK_NOTE
            if key in bookmarked:
                places = ["Bookmark"]
        else:
            status = STATUS_FEEDS_UNUSED if called_by else STATUS_NOT_USED
            note = _CHECK_NOTE if not called_by else (
                "Only measures that are themselves unused call it.")
        if note:
            note = " ".join([note, *warnings])
        if not places and status in (STATUS_INDIRECT, STATUS_BOOKMARK):
            live = used if status == STATUS_INDIRECT else bookmark_only
            places = [f"Through measure [{name}]" for _, name in sorted(called_by & live)]
        definition = details.get("expression") or ""
        rows.append({
            "Measure": key[1],
            "Table": key[0],
            "Status": status,
            "Where Used": _join_places(places),
            "Places Used": len(places),
            "Called By Measures": _join_names(called_by),
            "Calls Measures": _join_names(calls[key]),
            "Hidden": "Yes" if details.get("is_hidden") else "No",
            # A leading "=" would make Excel treat the DAX as a cell formula.
            "Definition": f" {definition}" if definition.startswith("=") else definition,
            "Note": note,
        })
    rows.sort(key=lambda row: (
        STATUS_ORDER.index(row["Status"]), row["Table"].casefold(), row["Measure"].casefold()))
    return rows


def count_by_status(rows):
    counts = dict.fromkeys(STATUS_ORDER, 0)
    for row in rows:
        counts[row["Status"]] += 1
    return counts


def _join_names(keys):
    return "; ".join(sorted((name for _, name in keys), key=str.casefold))


def _join_places(places):
    text = "\n".join(places[:_MAX_PLACES_LISTED])
    extra = len(places) - _MAX_PLACES_LISTED
    return f"{text}\n(and {extra} more)" if extra > 0 else text


def _layout_labels(report_layout):
    labels = {}
    for page in (report_layout or {}).get("pages", []):
        page_id = page.get("page_id")
        labels[(page_id, None)] = page.get("display_name") or page_id
        for visual in page.get("visuals", []):
            labels[(page_id, visual.get("visual_id"))] = (
                visual.get("display_name") or f"untitled {visual.get('visual_type') or 'visual'}")
    return labels


def _describe_place(ref, labels):
    page_id, visual_id = ref["page_id"], ref["visual_id"]
    if not page_id:
        return ref["usage"]
    page = labels.get((page_id, None), page_id)
    if not visual_id:
        return f"{ref['usage']}: {page}"
    visual = labels.get((page_id, visual_id), "visual")
    return f"{ref['usage']}: {page} / {visual} ({visual_id})"
