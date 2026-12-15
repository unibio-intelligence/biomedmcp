"""Continue the bounded MyGene mouse transcript array without a snapshot."""

import re

from ..contracts import ResearchResult
from ..errors import ResearchError
from ..runtime import digest
from . import REVISION

SOURCE = "mygene"
TAXON = 10090
POINTER = "/ensembl/0/transcript"
PAGE_SIZE = 25
MAX_TRANSCRIPTS = 1000
ENTREZ = re.compile(r"[1-9][0-9]{0,11}")
GENE = re.compile(r"ENSMUSG[0-9]+(?:\.[0-9]+)?")
TRANSCRIPT = re.compile(r"ENSMUST[0-9]+(?:\.[0-9]+)?")
CURSOR_PATTERN = r"^[a-f0-9]{64}\.[A-Za-z0-9_-]+$"


def annotation_pointer(payload):
    """MyGene returns one Ensembl annotation as an object and several as a list."""
    annotations = payload.get("ensembl") if isinstance(payload, dict) else None
    if isinstance(annotations, dict):
        return "/ensembl/transcript"
    if isinstance(annotations, list) and annotations and isinstance(annotations[0], dict):
        return POINTER
    return None


def primary_annotation(payload):
    annotations = payload.get("ensembl") if isinstance(payload, dict) else None
    if isinstance(annotations, dict):
        return annotations
    if isinstance(annotations, list) and annotations and isinstance(annotations[0], dict):
        return annotations[0]
    return {}


def qualified_transcripts(payload, gene_id):
    annotation = primary_annotation(payload)
    identity = payload.get("qualified_identity") if isinstance(payload, dict) else None
    transcripts = annotation.get("transcript")
    ensembl_gene = annotation.get("gene")
    if (
        not isinstance(identity, dict)
        or payload.get("taxid") != TAXON
        or identity.get("species") != TAXON
        or str(payload.get("_id")) != gene_id
        or identity.get("source_record_id") != gene_id
        or identity.get("entrez_id") != gene_id
        or not isinstance(ensembl_gene, str)
        or not GENE.fullmatch(ensembl_gene)
        or not isinstance(identity.get("ensembl_ids"), list)
        or ensembl_gene not in identity["ensembl_ids"]
        or not isinstance(transcripts, list)
        or not 0 < len(transcripts) <= MAX_TRANSCRIPTS
        or any(not isinstance(row, str) or not TRANSCRIPT.fullmatch(row) for row in transcripts)
        or len(set(transcripts)) != len(transcripts)
    ):
        return None
    fingerprint = digest({
        "gene_id": gene_id,
        "species": TAXON,
        "ensembl_gene": ensembl_gene,
        "source_release": payload.get("source_release"),
        "record_version": payload.get("_version"),
        "transcripts": transcripts,
    })
    return transcripts, ensembl_gene, fingerprint


def binding(gene_id, fingerprint):
    return {"source": SOURCE, "operation": "get:record", "pointer": POINTER,
            "id": gene_id, "species": TAXON, "fingerprint": fingerprint, "implementation": REVISION}


def action(codec, gene_id, fingerprint, offset, scope):
    cursor = codec.encode(query=binding(gene_id, fingerprint), offset=offset, scope=scope)
    return {"tool": "get", "arguments": {
        "entity": "gene", "id": gene_id, "species": TAXON, "sources": [SOURCE],
        "sections": ["transcripts"], "section_parameters": {"transcripts": {"cursor": fingerprint + "." + cursor}},
    }}


def issue(codec, request, section, proof, payload, *, scope):
    if (
        request.entity != "gene" or request.species != TAXON or not ENTREZ.fullmatch(request.id)
        or section.outcome != "data" or not section.truncated
        or section.recovery.get("snapshot_status") != "unavailable"
        or section.recovery.get("reason") != "snapshot_storage_capacity"
        or proof is None or proof.source != SOURCE or proof.record_id != request.id
    ):
        return None
    qualified = qualified_transcripts(payload, request.id)
    if qualified is None:
        return None
    transcripts, _, fingerprint = qualified
    pointer = annotation_pointer(section.data)
    omission = next((item for item in section.recovery.get("omissions", [])
                     if item.get("pointer") == pointer and item.get("kind") == "items"), None)
    if (
        pointer != annotation_pointer(payload)
        or not omission or omission.get("total") != len(transcripts)
        or omission.get("delivered") != PAGE_SIZE
        or primary_annotation(section.data).get("transcript") != transcripts[:PAGE_SIZE]
    ):
        return None
    section.recovery["transcript_followup"] = {
        "status": "available", "source": SOURCE, "pointer": pointer,
        "start": PAGE_SIZE, "total": len(transcripts), "transcript_sha256": fingerprint,
    }
    return action(codec, request.id, fingerprint, PAGE_SIZE, scope)


def validate_request(request, sections):
    if (
        request.entity != "gene" or request.species != TAXON or not ENTREZ.fullmatch(request.id)
        or sections != ["transcripts"] or request.sources != [SOURCE]
        or request.source_versions or set(request.section_parameters) != {"transcripts"}
    ):
        raise ResearchError("invalid_cursor", "Use the transcript continuation with its original mouse gene, taxon and source.")


def changed():
    return ResearchError(
        "source_version_changed", "The mouse transcript annotation changed since the original record.",
        correction="Repeat get_record for the original mouse gene to start with the current transcript order.",
    )


async def resume(service, request, cursor, *, scope, plan_only):
    from ..source_licensing import require_operation

    if not isinstance(cursor, str) or not re.fullmatch(CURSOR_PATTERN, cursor):
        raise ResearchError("invalid_cursor", "Use the transcript cursor returned by get_record.")
    fingerprint, signature = cursor.split(".", 1)
    codec = service.runtime.cursors
    offset = codec.decode(signature, query=binding(request.id, fingerprint), scope=scope)
    if not PAGE_SIZE <= offset < MAX_TRANSCRIPTS:
        raise ResearchError("invalid_cursor", "The transcript continuation has an invalid boundary.")
    require_operation(SOURCE, "get:record")
    if plan_only:
        return None

    async def acquire():
        try:
            record = await service.providers.record("gene", request.id, source=SOURCE, species=TAXON)
        except ResearchError as exc:
            if exc.code in {"unresolved_identity", "ambiguous_identifier"}:
                raise changed() from None
            raise
        qualified = qualified_transcripts(record, request.id)
        if qualified is None or qualified[2] != fingerprint:
            raise changed()
        transcripts, ensembl_gene, _ = qualified
        end = min(offset + PAGE_SIZE, len(transcripts))
        if end <= offset:
            raise changed()
        return {
            "gene_id": request.id, "species": TAXON, "ensembl_gene_id": ensembl_gene,
            "transcripts": transcripts[offset:end], "transcript_sha256": fingerprint,
            "page": {"start": offset, "end_exclusive": end, "total": len(transcripts), "exhausted": end == len(transcripts)},
            "url": f"https://mygene.info/v3/gene/{request.id}",
        }

    section, proof = await service._safe(
        SOURCE, "get:record", {"id": request.id, "species": TAXON, "view": POINTER,
                              "offset": offset, "transcript_sha256": fingerprint},
        acquire, scope=scope, freshness="fresh", record_id=request.id, retain_snapshot=False,
    )
    actions = []
    if proof and not section.data["page"]["exhausted"]:
        actions.append(action(codec, request.id, fingerprint, section.data["page"]["end_exclusive"], scope))
    elif (section.error or {}).get("code") == "source_version_changed":
        actions.append({"tool": "get", "arguments": {
            "entity": "gene", "id": request.id, "species": TAXON,
            "sources": [SOURCE], "sections": ["record"], "freshness": "fresh",
        }})
    return ResearchResult(
        entity=request.entity, outcome=section.outcome, sections={"transcripts": section},
        provenance=[proof] if proof else [], next_actions=actions,
    )
