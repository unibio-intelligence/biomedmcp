"""Versioned Human Protein Atlas tissue RNA aggregates."""

import hashlib
import io
import math
import re
import zipfile
from urllib.parse import quote

from ..errors import ResearchError
from ..study_workers import StudyWorkers
from .shapes import invalid_shape

VERSION = "26.0"
SITE = "https://v26.proteinatlas.org"
MEMBER = "rna_tissue_hpa.tsv"
# The current version host may redirect until the next release. Verify the
# reviewed bytes even when the publisher serves the current copy via www.
URL = SITE + "/download/tsv/" + MEMBER + ".zip"
CURRENT_URL = "https://www.proteinatlas.org/download/tsv/" + MEMBER + ".zip"
EXPORT_SHA256 = "275225cf5f2425ce71c574cd1b3f3debea1a5d4069728d8fef0c320e40138832"
MAX_TABLE_BYTES = 48_000_000
MAX_ROW_BYTES = 1024
HEADER = b"Gene\tGene name\tTissue\tTPM\tpTPM\tnTPM"
LOCALIZATION_MEMBER = "subcellular_location.tsv"
LOCALIZATION_URL = SITE + "/download/tsv/" + LOCALIZATION_MEMBER + ".zip"
LOCALIZATION_CURRENT_URL = "https://www.proteinatlas.org/download/tsv/" + LOCALIZATION_MEMBER + ".zip"
LOCALIZATION_SHA256 = "f01de8b4102bc0b8922d40cd036719830d3274392add11ea558229d652af3d08"
LOCALIZATION_HEADER = (
    "Gene\tGene name\tReliability\tMain location\tAdditional location\tExtracellular location\t"
    "Enhanced\tSupported\tApproved\tUncertain\tSingle-cell variation intensity\t"
    "Single-cell variation spatial\tCell cycle dependency\tGO id"
)
workers = StudyWorkers(workers=1, max_pending=1, thread_name="ubi-hpa-tissue",
                       busy_message="Human Protein Atlas table validation is busy; retry later.")


def tissue_index(raw, genes):
    digest = hashlib.sha256(raw).hexdigest()
    if digest != EXPORT_SHA256:
        raise ResearchError("source_contract_changed", "The Atlas export no longer matches the reviewed release.")
    records = {gene: {} for gene in genes}
    prefixes = {gene.encode("ascii"): gene for gene in genes}
    count = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != MEMBER:
                invalid_shape()
            if entries[0].file_size > MAX_TABLE_BYTES:
                raise ResearchError("source_resource_limit", "Atlas table exceeds its byte budget.")
            with archive.open(entries[0]) as table:
                if table.readline(MAX_ROW_BYTES + 1).rstrip(b"\r\n") != HEADER:
                    invalid_shape()
                while line := table.readline(MAX_ROW_BYTES + 1):
                    count += 1
                    if len(line) > MAX_ROW_BYTES or not line.endswith(b"\n"):
                        invalid_shape()
                    gene = prefixes.get(line.partition(b"\t")[0])
                    if gene is not None:
                        fields = line.decode("utf-8").rstrip("\r\n").split("\t")
                        if len(fields) != 6:
                            invalid_shape()
                        _, symbol, tissue, _, _, expression = fields
                        value = float(expression)
                        if (
                            not symbol or not tissue or tissue in records[gene] or len(records[gene]) >= 100
                            or not math.isfinite(value) or value < 0
                        ):
                            invalid_shape()
                        records[gene][tissue] = {"gene": gene, "gene_symbol": symbol, "tissue": tissue,
                                                 "value": value, "unit": "nTPM"}
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
        invalid_shape()
    if count == 0:
        invalid_shape()
    return records


def tissue_records(raw, gene):
    records = tissue_index(raw, [gene])
    return {
        "source": "protein-atlas",
        "source_release": VERSION,
        "dataset": "HPA RNA tissue gene data",
        "url": SITE + "/" + quote(gene, safe="") + "/tissue",
        "dataset_url": URL,
        "export_sha256": EXPORT_SHA256,
        "records": list(records[gene].values()),
    }


async def acquire(http, gene):
    if not re.fullmatch(r"ENSG[0-9]{11}", gene):
        raise ResearchError("unsupported_species", "The Atlas table requires one qualified human Ensembl gene.")
    raw = await http.get(URL, binary=True, redirect_to=CURRENT_URL)
    return await workers.run(tissue_records, raw, gene)


def validate_comparison(ensembl_ids, tissue):
    if (
        not isinstance(ensembl_ids, list) or not 2 <= len(ensembl_ids) <= 5
        or any(not isinstance(gene, str) or not re.fullmatch(r"ENSG[0-9]{11}", gene) for gene in ensembl_ids)
        or len(set(ensembl_ids)) != len(ensembl_ids)
        or not isinstance(tissue, str) or not re.fullmatch(r"[\w -]{1,80}", tissue) or not tissue.strip()
    ):
        raise ResearchError("invalid_parameters", "Select two to five distinct human Ensembl genes and one tissue name.")


async def compare_expression(http, ensembl_ids, tissue):
    validate_comparison(ensembl_ids, tissue)
    raw = await http.get(URL, binary=True, redirect_to=CURRENT_URL)
    by_gene = await workers.run(tissue_index, raw, ensembl_ids)
    matches = {
        gene: next((row for row in values.values() if row["tissue"].casefold() == tissue.strip().casefold()), None)
        for gene, values in by_gene.items()
    }
    return {
        "source_release": VERSION, "dataset": "HPA RNA tissue gene data", "unit": "nTPM",
        "url": URL, "export_sha256": EXPORT_SHA256, "requested_tissue": tissue,
        "records": [row for row in matches.values() if row is not None],
        "section_outcomes": {gene: {"outcome": "data" if row else "unavailable"}
                             for gene, row in matches.items()},
    }


def validate_localization(ensembl_id, search_by_location):
    if (
        not isinstance(ensembl_id, str) or not re.fullmatch(r"ENSG[0-9]{11}", ensembl_id)
        or search_by_location is not None and (
            not isinstance(search_by_location, str) or not re.fullmatch(r"[\w /()-]{1,80}", search_by_location)
            or not search_by_location.strip()
        )
    ):
        raise ResearchError("invalid_parameters", "Use an exact human Ensembl accession and an optional location name.")


def localization_records(raw, gene, include_reliability, location):
    if hashlib.sha256(raw).hexdigest() != LOCALIZATION_SHA256:
        raise ResearchError("source_contract_changed", "The Atlas localization export no longer matches the reviewed release.")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != LOCALIZATION_MEMBER:
                invalid_shape()
            if entries[0].file_size > 3_000_000:
                raise ResearchError("source_resource_limit", "Atlas localization table exceeds its byte budget.")
            header, *lines = archive.read(entries[0]).decode("utf-8").splitlines()
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
        invalid_shape()
    if header != LOCALIZATION_HEADER:
        invalid_shape()
    matched = [line.split("\t") for line in lines if line.startswith(gene + "\t")]
    if len(matched) > 1 or matched and len(matched[0]) != len(header.split("\t")):
        invalid_shape()
    result = {
        "ensembl_id": gene, "source_release": VERSION, "dataset": "HPA subcellular location",
        "url": SITE + "/" + gene + "/subcellular", "dataset_url": LOCALIZATION_URL,
        "export_sha256": LOCALIZATION_SHA256, "location_filter": location, "records": [],
    }
    if not matched:
        return {**result, "section_outcomes": {"localization": "unavailable"}}
    row = dict(zip(header.split("\t"), matched[0], strict=True))
    result["gene_symbol"] = row["Gene name"]
    if include_reliability:
        result["gene_reliability"] = row["Reliability"] or None
    for group in ("Main location", "Additional location", "Extracellular location"):
        for label in filter(None, row[group].split(";")):
            if location and label.casefold() != location.strip().casefold():
                continue
            term = {"location": label, "source_category": group}
            if include_reliability:
                term["reliability"] = [
                    level for level in ("Enhanced", "Supported", "Approved", "Uncertain")
                    if label in row[level].split(";")
                ]
            result["records"].append(term)
    result["coverage"] = {"scope": "exact gene and location export", "returned_rows": len(result["records"])}
    return result


async def localization(http, ensembl_id, include_reliability, search_by_location):
    validate_localization(ensembl_id, search_by_location)
    raw = await http.get(LOCALIZATION_URL, binary=True, redirect_to=LOCALIZATION_CURRENT_URL)
    return await workers.run(localization_records, raw, ensembl_id, include_reliability, search_by_location)
