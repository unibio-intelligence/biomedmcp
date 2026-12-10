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
workers = StudyWorkers(workers=1, max_pending=1, thread_name="ubi-hpa-tissue",
                       busy_message="Human Protein Atlas table validation is busy; retry later.")


def tissue_records(raw, gene):
    digest = hashlib.sha256(raw).hexdigest()
    if digest != EXPORT_SHA256:
        raise ResearchError("source_contract_changed", "The Atlas export no longer matches the reviewed release.")
    records = {}
    count = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != MEMBER:
                invalid_shape()
            if entries[0].file_size > MAX_TABLE_BYTES:
                raise ResearchError("source_resource_limit", "Atlas table exceeds its byte budget.")
            prefix = gene.encode("ascii") + b"\t"
            with archive.open(entries[0]) as table:
                if table.readline(MAX_ROW_BYTES + 1).rstrip(b"\r\n") != HEADER:
                    invalid_shape()
                while line := table.readline(MAX_ROW_BYTES + 1):
                    count += 1
                    if len(line) > MAX_ROW_BYTES or not line.endswith(b"\n"):
                        invalid_shape()
                    if line.startswith(prefix):
                        fields = line.decode("utf-8").rstrip("\r\n").split("\t")
                        if len(fields) != 6:
                            invalid_shape()
                        _, symbol, tissue, _, _, expression = fields
                        value = float(expression)
                        if (
                            not symbol or not tissue or tissue in records or len(records) >= 100
                            or not math.isfinite(value) or value < 0
                        ):
                            invalid_shape()
                        records[tissue] = {"gene": gene, "gene_symbol": symbol, "tissue": tissue,
                                           "value": value, "unit": "nTPM"}
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
        invalid_shape()
    if count == 0:
        invalid_shape()
    return {
        "source": "protein-atlas",
        "source_release": VERSION,
        "dataset": "HPA RNA tissue gene data",
        "url": SITE + "/" + quote(gene, safe="") + "/tissue",
        "dataset_url": URL,
        "export_sha256": digest,
        "records": list(records.values()),
    }


async def acquire(http, gene):
    if not re.fullmatch(r"ENSG[0-9]{11}", gene):
        raise ResearchError("unsupported_species", "The Atlas table requires one qualified human Ensembl gene.")
    raw = await http.get(URL, binary=True, redirect_to=CURRENT_URL)
    return await workers.run(tissue_records, raw, gene)
