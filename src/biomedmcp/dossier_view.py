"""Compact dossier sections for model context without hiding acquired evidence.

Two steps, applied only to build_dossier output:

1. Factor rows (lossless). In a list of at least three objects, values that are
   identical in every row move to one ``shared`` object; each row keeps only
   the values that differ. Nested objects factor the same way, so a row is
   reconstructed as ``deep_merge(shared, row)``.
2. Bound each section. A section still above its byte budget keeps a leading
   window of rows, says how many were withheld, and gets a schema-validated
   ``get_record`` follow-up that returns the complete section. The section's
   evidence resource, acquired before compaction, keeps the full bounded view.

Withheld rows are context management, never absence.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

SECTION_BYTES = 9000
MIN_ROWS = 3
VIEW = "factored_rows"
RECONSTRUCTION = "Each complete row is shared deep-merged with that row; row values take precedence."


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, default=str).encode())


def _shared(rows: list[dict]) -> dict:
    """Keys present in every row with identical values; nested objects recurse."""
    first, shared = rows[0], {}
    for key, value in first.items():
        if not all(key in row for row in rows[1:]):
            continue
        if all(row[key] == value for row in rows[1:]):
            shared[key] = deepcopy(value)
        elif isinstance(value, dict) and all(isinstance(row[key], dict) for row in rows[1:]):
            nested = _shared([row[key] for row in rows])
            if nested:
                shared[key] = nested
    return shared


def _remainder(row: dict, shared: dict) -> dict:
    output = {}
    for key, value in row.items():
        if key not in shared:
            output[key] = value
        elif isinstance(shared[key], dict) and isinstance(value, dict) and shared[key] != value:
            rest = _remainder(value, shared[key])
            if rest:
                output[key] = rest
    return output


def deep_merge(shared: dict, row: dict) -> dict:
    merged = deepcopy(shared)
    for key, value in row.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def factor(value: Any) -> Any:
    """Recursively factor qualifying row lists; return an equivalent value."""
    if isinstance(value, dict):
        return {key: factor(item) for key, item in value.items()}
    if not isinstance(value, list):
        return value
    items = [factor(item) for item in value]
    if len(items) < 3 or not all(isinstance(item, dict) and item for item in items):
        return items
    shared = _shared(items)
    if not shared:
        return items
    rows = [_remainder(item, shared) for item in items]
    # Factoring is only a view: verify it reconstructs exactly before using it.
    if [deep_merge(shared, row) for row in rows] != items:
        return items
    packed = {"view": VIEW, "row_count": len(items), "shared": shared, "rows": rows}
    return packed if size(packed) < size(items) else items


def unfactor(value: Any) -> Any:
    if isinstance(value, dict):
        if value.get("view") == VIEW and isinstance(value.get("rows"), list):
            shared = unfactor(value.get("shared", {}))
            return [deep_merge(shared, unfactor(row)) for row in value["rows"]]
        return {key: unfactor(item) for key, item in value.items()}
    if isinstance(value, list):
        return [unfactor(item) for item in value]
    return value


def _row_lists(value: Any, path=()) -> list[tuple[tuple, list]]:
    """Row containers (factored rows or plain lists), longest serialized first."""
    found = []
    if isinstance(value, dict):
        if value.get("view") == VIEW and isinstance(value.get("rows"), list):
            found.append((path + ("rows",), value["rows"]))
        else:
            for key, item in value.items():
                found.extend(_row_lists(item, path + (key,)))
    elif isinstance(value, list):
        if len(value) > MIN_ROWS:
            found.append((path, value))
        for index, item in enumerate(value):
            found.extend(_row_lists(item, path + (index,)))
    return sorted(found, key=lambda pair: size(pair[1]), reverse=True)


def bound_section(data: Any, budget: int = SECTION_BYTES) -> tuple[Any, dict[str, int]]:
    """Keep leading rows of the largest lists until the section fits its budget."""
    data = deepcopy(data)
    withheld: dict[str, int] = {}
    for _ in range(64):
        if size(data) <= budget:
            break
        lists = [(path, rows) for path, rows in _row_lists(data) if len(rows) > MIN_ROWS]
        if not lists:
            break
        path, rows = lists[0]
        keep = max(MIN_ROWS, len(rows) * 2 // 3)
        pointer = "/" + "/".join(str(part) for part in path)
        withheld[pointer] = withheld.get(pointer, 0) + len(rows) - keep
        del rows[keep:]
    return data, withheld


def strip_empty_filters(query: Any) -> None:
    if isinstance(query, dict) and isinstance(query.get("filters"), dict):
        query["filters"] = {k: v for k, v in query["filters"].items() if v not in (None, [], {})}


def compact_dossier(result, arguments: dict) -> None:
    """Mutate a build_dossier ResearchResult into its compact model view."""
    from .domain import WORKFLOWS

    entity = WORKFLOWS[arguments["workflow"]][0]
    record_id = result.query.get("id") or arguments["focus"]
    requested = arguments.get("section_parameters") or {}
    actions = []
    if result._omitted_evidence is None and any(size(s.data) > SECTION_BYTES for s in result.sections.values()):
        result._omitted_evidence = {
            "records": list(result.records),
            "sections": {name: section.data for name, section in result.sections.items()},
        }
    for name, section in result.sections.items():
        if section.data is None:
            continue
        if isinstance(section.data, dict):
            strip_empty_filters(section.data.get("query"))
        before = size(section.data)
        view = factor(section.data)
        view, withheld = bound_section(view)
        excerpted = False
        if size(view) > SECTION_BYTES and entity in {"drug", "disease"}:
            from .evidence import bound

            # These sections carry provider records, not aligned scientific
            # arrays. Keep useful leading fields/rows while the evidence
            # snapshot preserves the complete acquired window.
            original = unfactor(view)
            for row_limit, text_limit in ((3, 400), (2, 200), (1, 100), (1, 40)):
                view, excerpted = bound(original, rows=row_limit, string_limit=text_limit)
                if size(view) <= SECTION_BYTES:
                    break
        if size(view) >= before and not withheld and not excerpted:
            continue
        section.data = view
        if not withheld and not excerpted:
            continue
        section.truncated = True
        total = sum(withheld.values())
        section.warnings.append(
            ("Compact dossier view includes bounded field excerpts; omitted text and rows are not absence. "
             if excerpted else f"Compact dossier view withheld {total} rows to fit model context; withheld rows are not absence. ")
            + "Use the next_actions request for this section or its evidence resource for the complete view."
        )
        section.recovery.setdefault(
            "dossier_view",
            {"reason": "dossier_section_budget", "withheld_rows": withheld,
             "field_excerpts": excerpted, "section_byte_budget": SECTION_BYTES},
        )
        if entity == "article" or name in {"literature", "related_trials", "related_articles", "identity"}:
            continue
        arguments_for_section = {"entity": entity, "id": record_id, "sections": [name]}
        if entity == "variant":
            if arguments.get("assembly"):
                arguments_for_section["assembly"] = arguments["assembly"]
        else:
            arguments_for_section["species"] = arguments.get("species", 9606)
        if name in requested and requested[name] is not None:
            arguments_for_section["section_parameters"] = {name: requested[name]}
        actions.append({"tool": "get", "arguments": arguments_for_section})
    if any(section.data is not None and _has_view(section.data) for section in result.sections.values()):
        result.query["dossier_view"] = {
            "row_view": VIEW,
            "reconstruction": RECONSTRUCTION,
            "section_byte_budget": SECTION_BYTES,
        }
    # Section follow-ups first; existing continuation requests keep their order.
    result.next_actions = actions + [a for a in result.next_actions if a not in actions]


def _has_view(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("view") == VIEW or any(_has_view(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_view(item) for item in value)
    return False
