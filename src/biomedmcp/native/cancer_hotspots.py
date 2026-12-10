"""Bounded projection of the publisher's versioned single-residue hotspot table."""

import re

from ..errors import ResearchError
from .http import segment
from .shapes import collection, invalid_shape

ORIGIN = "https://www.cancerhotspots.org/"
LICENSE = "https://opendatacommons.org/licenses/odbl/1-0/"
RELEASE = "Cancer Hotspots v3"
SUBSTITUTION = re.compile(r"([ACDEFGHIKLMNPQRSTVWY])([1-9][0-9]{0,6})([ACDEFGHIKLMNPQRSTVWY])")
RESIDUE = re.compile(r"[ACDEFGHIKLMNPQRSTVWYX][1-9][0-9]{0,6}")
TRANSCRIPT = re.compile(r"ENST[0-9]{11}(?:\.[0-9]+)?")


async def lookup(http, identity):
    gene, change = identity["gene"], identity["change"]
    match = SUBSTITUTION.fullmatch(change)
    if match is None or match[1] == match[3]:
        raise ResearchError("unsupported_variant", "Cancer Hotspots requires one amino acid substitution.")
    reference, position, alternate = match[1], int(match[2]), match[3]
    endpoint = ORIGIN + "api/hotspots/single/byGene/" + segment(gene)
    rows = collection(await http.get(endpoint, params={"version": "v3"}), ())
    records = []
    transcripts = set()
    reference_conflict = False
    for row in rows:
        if row.get("hugoSymbol") != gene:
            raise ResearchError("identity_mismatch", "Cancer Hotspots returned a different gene.")
        if row.get("type") == "in-frame indel":
            continue
        residue = row.get("residue")
        if row.get("type") != "single residue" or not isinstance(residue, str) or not RESIDUE.fullmatch(residue):
            invalid_shape()
        if int(residue[1:]) != position:
            continue
        coordinates = row.get("aminoAcidPosition")
        transcript, count = row.get("transcriptId"), row.get("tumorCount")
        variants = row.get("variantAminoAcid")
        if (
            not isinstance(coordinates, dict)
            or any(type(coordinates.get(key)) is not int or coordinates[key] != position for key in ("start", "end"))
            or not isinstance(transcript, str) or not TRANSCRIPT.fullmatch(transcript) or transcript in transcripts
            or type(count) is not int or count < 1 or not isinstance(variants, dict)
        ):
            invalid_shape()
        if residue[0] != reference:
            reference_conflict |= residue[0] != "X"
            continue
        observed = variants.get(alternate)
        if alternate in variants and (type(observed) is not int or not 1 <= observed <= count):
            invalid_shape()
        transcripts.add(transcript)
        records.append({
            "id": f"{gene}:{transcript}:{reference}{position}",
            "gene": gene, "transcript_id": transcript, "residue": f"{reference}{position}",
            "requested_substitution": change, "residue_tumor_count": count,
            "requested_substitution_tumor_count": observed,
            "requested_substitution_status": "reported_in_hotspot" if observed is not None else "not_reported",
            "url": f"{endpoint}?version=v3",
        })
    if not records and reference_conflict:
        raise ResearchError(
            "identity_mismatch", "Cancer Hotspots reports a different reference residue at the requested position.",
            correction="Verify the reference residue and transcript before retrying the substitution.",
        )
    return {
        "source": "cancerhotspots", "source_release": RELEASE, "records": records, "identity": identity,
        "url": ORIGIN + "#/download",
        "database_license": {"id": "ODbL-1.0", "url": LICENSE, "publisher": "Memorial Sloan Kettering Cancer Center"},
        "interpretation": "Published tumor counts in the source hotspot cohort. A missing substitution count does "
                          "not establish zero observations, population frequency, or a clinical classification.",
    }
