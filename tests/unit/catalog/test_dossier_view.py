"""Compact dossier view: lossless row factoring, bounded sections, explicit continuation."""

import json

from biomedmcp.contracts import ResearchResult, Section
from biomedmcp.dossier_view import SECTION_BYTES, VIEW, bound_section, compact_dossier, factor, size, unfactor
from biomedmcp.public_catalog import validated_action


def expression_rows(count):
    return [
        {
            "record_type": "expression",
            "source": "gtex",
            "gene_identity": {"gencode_id": "ENSG00000130164.14", "dataset_id": "gtex_v10"},
            "method": "Provider-reported tissue median; no local summary calculation." * 3,
            "unit": "TPM",
            "input_locator": {"endpoint": "/expression/medianGeneExpression", "page": 0, "row_index": i},
            "tissueSiteDetailId": f"Tissue_{i}",
            "median": float(i),
        }
        for i in range(count)
    ]


def test_factoring_is_lossless_and_keeps_varying_values_per_row():
    rows = expression_rows(25)
    packed = factor({"data": rows})
    view = packed["data"]
    assert view["view"] == VIEW and view["row_count"] == 25
    assert view["shared"]["unit"] == "TPM"
    assert view["shared"]["input_locator"] == {"endpoint": "/expression/medianGeneExpression", "page": 0}
    assert view["rows"][3] == {"input_locator": {"row_index": 3}, "tissueSiteDetailId": "Tissue_3", "median": 3.0}
    assert unfactor(packed) == {"data": rows}
    assert size(packed) < size({"data": rows}) / 2


def test_factoring_leaves_short_or_heterogeneous_lists_unchanged():
    assert factor([{"a": 1}, {"a": 1}]) == [{"a": 1}, {"a": 1}]
    assert factor([1, 2, 3, 4]) == [1, 2, 3, 4]
    assert factor([{"a": 1}, {"b": 2}, {"c": 3}]) == [{"a": 1}, {"b": 2}, {"c": 3}]


def test_bounding_withholds_rows_with_pointers_and_keeps_a_minimum():
    data = {"rows": [{"text": "x" * 500, "n": i} for i in range(60)]}
    bounded, withheld = bound_section(data, budget=4000)
    assert size(bounded) <= 4000 or len(bounded["rows"]) == 3
    assert withheld["/rows"] == 60 - len(bounded["rows"])
    assert bounded["rows"][0]["n"] == 0


def dossier(rows):
    return ResearchResult(
        entity="gene",
        outcome="data",
        sections={
            "expression": Section(outcome="data", data={"data": rows}, recovery={"snapshot_status": "available"}),
            "druggability": Section(outcome="data", data={"tractability": [{"label": "small molecule"}]}),
            "literature": Section(outcome="data", data={"records": [], "query": {"filters": {"gene": None}}}),
        },
        query={"id": "ENSG00000130164.14", "workflow": "target_dossier"},
    )


def test_compact_dossier_adds_a_valid_follow_up_only_for_withheld_sections():
    rows = [{**row, "note": f"distinct annotation {i} " * 30} for i, row in enumerate(expression_rows(80))]
    result = dossier(rows)
    compact_dossier(result, {"workflow": "target_dossier", "focus": "LDLR", "species": 9606})
    section = result.sections["expression"]
    assert section.truncated and size(section.data) <= SECTION_BYTES * 1.5
    assert "not absence" in section.warnings[-1]
    assert section.recovery["snapshot_status"] == "available"
    assert section.recovery["dossier_view"]["reason"] == "dossier_section_budget"
    assert result.sections["druggability"].data == {"tractability": [{"label": "small molecule"}]}
    assert result.sections["literature"].data["query"]["filters"] == {}
    assert result.query["dossier_view"]["row_view"] == VIEW
    [action] = result.next_actions
    action = validated_action(action)
    assert action == {
        "tool": "get_record",
        "arguments": {
            "entity": "gene",
            "id": "ENSG00000130164.14",
            "sections": ["expression"],
            "species": 9606,
        },
    }


def test_compact_dossier_factors_without_withholding_small_sections():
    result = dossier(expression_rows(12))
    compact_dossier(result, {"workflow": "target_dossier", "focus": "LDLR"})
    section = result.sections["expression"]
    assert not section.truncated and not result.next_actions
    assert unfactor(section.data) == {"data": expression_rows(12)}
    ResearchResult.model_validate(json.loads(result.model_dump_json()))


def test_variant_follow_up_uses_the_variant_task_and_assembly():
    result = ResearchResult(
        entity="variant",
        outcome="data",
        sections={"civic": Section(outcome="data", data={"rows": [{"t": f"{i}" + "y" * 400} for i in range(80)]})},
        query={"id": "BRAF V600E"},
    )
    compact_dossier(result, {"workflow": "variant_dossier", "focus": "BRAF V600E", "assembly": "grch38"})
    action = validated_action(result.next_actions[0])
    assert action["tool"] == "get_variant_evidence"
    assert action["arguments"] == {"id": "BRAF V600E", "sections": ["civic"], "assembly": "grch38"}
