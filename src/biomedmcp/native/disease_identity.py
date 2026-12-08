"""Preferred ontology labels and explicit obsolescence, without guessed redirects."""

import re


def annotation(row):
    if not isinstance(row, dict):
        return {}
    namespace = str(row.get("_id", "")).split(":", 1)[0]
    value = row.get({"MONDO": "mondo", "DOID": "disease_ontology"}.get(namespace), {})
    return value if isinstance(value, dict) else {}


def preferred_label(row):
    value = annotation(row)
    label = value.get("label") or value.get("name") or row.get("name") or ""
    return label if isinstance(label, str) else ""


def obsolete(row):
    value = annotation(row)
    return value.get("is_obsolete") is True or preferred_label(row).casefold().startswith("obsolete ")


def alternatives(row):
    value = annotation(row)
    output = []
    for field in ("replaced_by", "consider"):
        values = value.get(field, [])
        values = values if isinstance(values, list) else [values]
        output.extend(x for x in values if isinstance(x, str) and re.fullmatch(r"(?:MONDO|DOID|OMIM|ORPHANET):\d+", x))
    return sorted(set(output))[:25]
