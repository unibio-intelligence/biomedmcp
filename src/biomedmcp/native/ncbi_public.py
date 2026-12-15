"""Hosted NCBI assembly associations and provider-inferred orthology."""

from ..errors import ResearchError
from ..pagination import page_from
from ..public_release import gated, selected_fields
from .shapes import collection, invalid_shape

ASSEMBLY_OPERATIONS = {"search_ncbi_data", "get_genome_data", "get_assembly_data"}
ASSOCIATION_OPERATIONS = {"find_orthologs", "search_project_sample"}
# Common reference models: house mouse, Norway rat, zebrafish and rhesus macaque.
MODEL_TAXA = (10090, 10116, 7955, 9544)


def validate_association_scope(operation, params):
    if operation == "find_orthologs" and (
        params["source_tax_id"] != 9606 or any(taxon not in MODEL_TAXA for taxon in params["target_tax_ids"])
        or params.get("max_results", 25) != 25
    ):
        raise gated("ncbi", message="Public orthology uses an exact human GeneID, reviewed model taxa and a fixed 25-row window.")
    if operation == "search_project_sample" and (
        params.get("search_type", "bioproject") != "bioproject"
        or params.get("include_metadata") is True or params.get("include_related")
    ):
        raise gated("ncbi", message="Public BioProject lookup returns human assembly accessions and links.")


def validate_assembly_scope(operation, params):
    if operation == "search_ncbi_data":
        query = params.get("query")
        human_taxon = params.get("tax_id") == 9606 or params.get("organism") == "Homo sapiens"
        human_query = query in ("9606", "Homo sapiens") and params.get("data_type", "genomes") == "genomes"
        without_explicit_taxon = params.get("tax_id") is None and params.get("organism") is None
        if params.get("data_type", "genomes") not in {"genomes", "assemblies"} or not (
            human_taxon or human_query and without_explicit_taxon
        ):
            raise gated("ncbi", message="Hosted assembly discovery requires the human taxon (9606).")
    if operation == "get_genome_data" and params.get("info_type", "full") not in ("summary", "full"):
        raise gated("ncbi", message="Hosted genome records serve human assembly metadata.")
    if operation == "get_assembly_data" and params.get("report_type", "info") not in ("stats", "info"):
        raise gated("ncbi", message="Hosted assembly reports serve human metadata and statistics.")
    if operation != "search_ncbi_data" and params.get("page_token") is not None:
        raise gated("ncbi", message="An exact human assembly report takes no page token.")


def project_assembly_reports(payload, operation, params):
    rows = collection(payload, ("records",))
    records = []
    for row in rows:
        organism = row.get("organism")
        if not isinstance(organism, dict) or type(organism.get("tax_id")) is not int:
            invalid_shape()
        if organism["tax_id"] != 9606:
            raise gated("ncbi", message="Hosted assembly reports serve human records only.")
        accession = row["accession"]
        records.append({
            "accession": accession, "organism": {"tax_id": 9606, "organism_name": "Homo sapiens"},
            "url": f"https://www.ncbi.nlm.nih.gov/datasets/genome/{accession}/",
            "assembly_info": selected_fields(row.get("assembly_info", {}), (
                "assembly_name", "assembly_level", "assembly_status", "refseq_category", "release_date",
            )),
            "assembly_stats": selected_fields(row.get("assembly_stats", {}), (
                "total_sequence_length", "total_ungapped_length", "number_of_chromosomes",
                "number_of_scaffolds", "number_of_contigs", "scaffold_n50", "contig_n50", "gc_percent",
            )),
        })
    result = selected_fields(payload, ("_provider_page", "pagination", "query_role", "info_type",
                                      "report_type", "data_type", "url", "warnings", "section_outcomes"))
    page = page_from(payload, offset=0, limit=25)
    confirmed_end = (
        operation != "search_ncbi_data"
        or params.get("page_token") is None and page.total == len(records)
    )
    if confirmed_end and not page.exhausted:
        page = page.model_copy(update={"exhausted": True, "continuation": None, "next_offset": None})
        result.update(_provider_page=page.model_dump(), pagination=page.public_metadata())
    result["records"] = records
    return result


def association_page(payload, records, params, omit=0):
    page = page_from(payload, offset=0, limit=25)
    if not params.get("page_token") and page.total == page.raw_count and not page.exhausted:
        # Assembly reports sometimes include a token on the final full page.
        page = page.model_copy(update={"exhausted": True, "continuation": None, "next_offset": None})
    if omit:
        page = page.model_copy(update={"filtered_count": page.filtered_count + omit,
                                      "filtering": {**page.filtering, "outside_public_projection": omit}})
    return {"records": records, "_provider_page": page.model_dump(), "pagination": page.public_metadata()}


def project_bioproject(payload, params):
    project = params["accession"]
    if payload.get("association_accession") != project or payload.get("search_type") != "bioproject":
        invalid_shape()
    rows = collection(payload, ("records",))
    records = [{"id": row["accession"], "tax_id": 9606, "bioproject_accession": project,
                "url": f"https://www.ncbi.nlm.nih.gov/datasets/genome/{row['accession']}/"}
               for row in rows if row["organism"]["tax_id"] == 9606]
    omitted = len(rows) - len(records)
    result = {
        **association_page(payload, records, params, omitted), "bioproject_accession": project,
        "url": f"https://www.ncbi.nlm.nih.gov/bioproject/{project}/",
    }
    if omitted:
        result["section_outcomes"] = {"projection": "partial"}
        result["warnings"] = ["The provider window also contained records outside the human assembly scope."]
    return result


def project_orthology(payload, params):
    root = payload["source_gene"]["gene"]
    if root["gene_id"] != str(params["gene_id"]) or root["tax_id"] != "9606":
        invalid_shape()
    rows = collection(payload, ("relationship_assertions",))
    candidates = collection(payload, ("unqualified_candidates",))
    records = [
        {
            **selected_fields(row, ("source_gene_id", "source_tax_id", "target_gene_id", "target_tax_id",
                                    "assertion_type", "method", "group_ids", "inputs")),
            "url": f"https://www.ncbi.nlm.nih.gov/gene/{row['target_gene_id']}",
        }
        for row in rows
    ]
    unqualified = sum(row["reason"] == "shared_reported_ortholog_group_unavailable" for row in candidates)
    result = {
        **association_page(payload, records, params, unqualified),
        "source_gene": {"gene_id": root["gene_id"], "tax_id": root["tax_id"]},
        "source_provenance": payload["source_provenance"],
        "target_tax_ids": params["target_tax_ids"],
        "url": f"https://www.ncbi.nlm.nih.gov/gene/{root['gene_id']}",
        "warnings": ["These relationships are inferred by NCBI. Missing shared group annotations do not establish absence."],
    }
    if unqualified:
        result["section_outcomes"] = {"orthology": "partial"}
    return result


class AssociationCursor:
    """Bind a provider page token to its exact request and caller."""

    def __init__(self, runtime, operation, params, scope):
        self.runtime = runtime
        self.binding = {"source": "ncbi", "operation": operation,
                        "params": {key: value for key, value in params.items() if key != "page_token"}}
        self.scope = scope
        self.token = params.get("page_token")
        self.page = runtime.cursors.decode(self.token, query=self.binding, scope=scope) if self.token else 0

    @staticmethod
    def cache_key(cursor):
        from ..runtime import digest

        return "ncbi-association-page:" + digest(cursor)

    async def resume(self, params):
        if self.token is None:
            return params
        provider_token = await self.runtime.cache.get(self.cache_key(self.token))
        if not isinstance(provider_token, str) or not provider_token or len(provider_token) > 8192:
            raise ResearchError("expired_cursor", "NCBI page state expired. Restart the search.")
        return {**params, "page_token": provider_token}

    async def issue(self, provider_token):
        from ..pagination import CURSOR_TTL

        if self.page >= 63:
            return None
        cursor = self.runtime.cursors.encode(query=self.binding, scope=self.scope, offset=self.page + 1)
        if await self.runtime.cache.put(self.cache_key(cursor), provider_token, CURSOR_TTL) is False:
            return None
        return cursor
