"""Canonical public operation contracts; native service methods remain internal primitives."""

from __future__ import annotations

from copy import deepcopy
from functools import cache
from typing import Annotated, Literal, Union

from pydantic import Field, TypeAdapter, create_model, model_validator

from .contracts import (
    Entity,
    Freshness,
    FulltextWindow,
    GetRequest,
    RelateRequest,
    ResolveRequest,
    SearchFilters,
    SearchRequest,
    SourceRequest,
    StrictModel,
    WorkflowRequest,
)
from .domain import SEARCH_FILTERS, WORKFLOWS
from .examples import description as example_description
from .extensions import PROFILE_MODELS, StudyRequest
from .native.catalog import ADVANCED, RECORD_OWNER, RELATIONS, SEARCH_SOURCES, SECTION_DEPENDENCIES
from .native.catalog import SECTIONS as NATIVE_SECTIONS
from .native.mouse_transcripts import CURSOR_PATTERN as MOUSE_TRANSCRIPT_CURSOR
from .pagination import MAX_PROVIDER_PAGE
from .source_licensing import review as license_review
from .trial_records import TRIAL_RESULTS_GUIDANCE


def released(source):
    """Static source license policy; unreleased owners are not advertised."""
    return license_review(source)["release_status"] == "eligible"


# Advertise only sections whose owning source is released under the source
# license policy. Runtime gates still reject unreleased owners independently.
SECTIONS = {
    kind: {section: owner for section, owner in sections.items() if released(owner)}
    for kind, sections in NATIVE_SECTIONS.items()
}

SEARCH_TASKS = {"article": "search_literature", "trial": "search_trials"}
GET_TASKS = {"variant": "get_variant_evidence"}
# Public verb_object tool names over native primitives. Native follow-up
# actions are translated here; superseded names are not accepted as aliases.
PUBLIC_TOOLS = {
    "search": "search_records",
    "get": "get_record",
    "resolve": "resolve_entity",
    "relate": "find_related",
    "research": "build_dossier",
    "query_source": "query_source",
    "study_analysis": "analyze_study",
}
NATIVE_OPERATIONS = {public: native for native, public in PUBLIC_TOOLS.items()}
STUDY_ANALYSES = {
    "gene_profile": "query",
    "mutation_cohort": "cohort",
    "survival": "survival",
    "compare": "compare",
    "co_occurrence": "co_occurrence",
    "filter_cohort": "filter",
    "top_mutated": "top_mutated",
}


def fields_model(name, origin, names):
    return create_model(
        name,
        __base__=StrictModel,
        **{
            key: (origin.model_fields[key].annotation, deepcopy(origin.model_fields[key]))
            for key in sorted(names)
        },
    )


LiteratureFilters = fields_model("LiteratureFilters", SearchFilters, SEARCH_FILTERS["article"])
for name, description in {
    "source": "Literature source. Use europepmc or all for no_preprints/open_access; PubMed does not support those filters.",
    "no_preprints": "Exclude preprints using Europe PMC. Set source=europepmc or all; omit for PubMed.",
    "open_access": "Filter open-access status using Europe PMC. Set source=europepmc or all; omit for PubMed.",
}.items():
    LiteratureFilters.model_fields[name].description = description
LiteratureFilters.model_rebuild(force=True)
TrialFilters = fields_model("TrialFilters", SearchFilters, SEARCH_FILTERS["trial"])
ordinary_kinds = tuple(k for k, sources in SEARCH_SOURCES.items() if sources and k not in SEARCH_TASKS)
ordinary_fields = set().union(*(SEARCH_FILTERS[k] for k in ordinary_kinds))
RecordFilters = fields_model("RecordFilters", SearchFilters, ordinary_fields)


class SearchBase(StrictModel):
    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=10, ge=1, le=25)
    cursor: str | None = Field(
        default=None, max_length=2048, description="next_cursor from the previous page."
    )
    output: Literal["summary", "full"] = Field(
        default="summary",
        description="summary trims excerpts; full keeps source fields. Omitted evidence stays recoverable.",
    )
    freshness: Freshness = Field(default="cached_if_fresh", description="fresh bypasses the cache.")


class LiteratureSearch(SearchBase):
    filters: LiteratureFilters = Field(default_factory=LiteratureFilters)

    @model_validator(mode="after")
    def date_range(self):
        if self.filters.date_from and self.filters.date_to and self.filters.date_from > self.filters.date_to:
            from pydantic import ValidationError

            raise ValidationError.from_exception_data(type(self).__name__, [
                {"type": "value_error", "loc": ("filters", field), "input": None,
                 "ctx": {"error": ValueError("date_from must not be after date_to")}}
                for field in ("date_from", "date_to")
            ])
        return self


class TrialSearch(SearchBase):
    filters: TrialFilters = Field(default_factory=TrialFilters)


class RecordSearch(SearchBase):
    entity: Literal[ordinary_kinds]
    filters: RecordFilters = Field(default_factory=RecordFilters)

    @model_validator(mode="after")
    def supported_filters(self):
        unused = self.filters.model_fields_set - SEARCH_FILTERS[self.entity]
        if unused:
            raise ValueError(f"Unsupported {self.entity} filters: {', '.join(sorted(unused))}")
        return self


# Encode the entity-dependent constraints in the advertised schema as well as runtime validation.
RecordSearch.model_config["json_schema_extra"] = {
    "allOf": [
        {
            "if": {"properties": {"entity": {"const": kind}}, "required": ["entity"]},
            "then": {"properties": {"filters": {"propertyNames": {"enum": sorted(SEARCH_FILTERS[kind])}}}},
        }
        for kind in ordinary_kinds
    ]
}


class ExpressionParameters(StrictModel):
    tissue_id: str | None = Field(
        default=None, max_length=128, description="GTEx tissue, e.g. Liver. Filters gene_median; required for gene_tissue (individual reported values)."
    )
    query_type: Literal["gene_median", "gene_tissue"] = "gene_median"
    limit: int = Field(default=10, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=MAX_PROVIDER_PAGE, description="Zero-based page.")


class QTLParameters(StrictModel):
    tissue_id: str = Field(min_length=1, max_length=128, description="GTEx tissue, e.g. Liver.")
    analysis_mode: Literal["gene_associations", "metasoft", "dynamic"] = "gene_associations"
    variant_id: str | None = Field(default=None, max_length=128)
    phenotype_id: str | None = Field(default=None, min_length=1, max_length=128)
    p_value_threshold: float = Field(default=0.05, gt=0, le=1)
    limit: int = Field(default=10, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=MAX_PROVIDER_PAGE, description="Zero-based page.")


class GeneAnnotationParameters(StrictModel):
    limit: int = Field(default=10, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=MAX_PROVIDER_PAGE, description="Zero-based page.")


class TranscriptParameters(GeneAnnotationParameters):
    cursor: str | None = Field(
        default=None, max_length=2048, pattern=MOUSE_TRANSCRIPT_CURSOR,
        description="Use the cursor emitted to recover a mouse gene record's omitted transcripts.",
    )

    @model_validator(mode="after")
    def fixed_continuation_window(self):
        if self.cursor is not None and self.model_fields_set & {"limit", "page"}:
            raise ValueError("The transcript cursor fixes the page boundary and size.")
        return self


class FulltextParameters(FulltextWindow):
    """One-based inclusive lines, end >= start, up to 100. Defaults: 1–100."""


class AssetParameters(StrictModel):
    limit: int = Field(default=10, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=10000)


class CivicParameters(StrictModel):
    limit: int = Field(default=10, ge=1, le=25, description="CIViC page size; maximum 25.")
    collection: Literal["evidenceItems", "assertions"] | None = Field(
        default=None, description="Required with cursor."
    )
    cursor: str | None = Field(
        default=None, min_length=1, max_length=2048, description="Continuation from a previous CIViC page."
    )

    @model_validator(mode="after")
    def continuation_collection(self):
        if self.cursor is not None and self.collection is None:
            raise ValueError("CIViC continuation requires one collection")
        return self


class InterProParameters(StrictModel):
    limit: int = Field(default=25, ge=1, le=25, strict=True)
    cursor: str | None = Field(default=None, min_length=1, max_length=2048)


class RecordParameters(StrictModel):
    expression: ExpressionParameters | None = None
    eqtl: QTLParameters | None = None
    sqtl: QTLParameters | None = None
    transcripts: TranscriptParameters | None = None
    exons: GeneAnnotationParameters | None = None
    genetics: GeneAnnotationParameters | None = None
    fulltext: FulltextParameters | None = None
    assets: AssetParameters | None = None
    civic: CivicParameters | None = None
    domains: InterProParameters | None = None
    complexes: InterProParameters | None = None


get_kinds = tuple(k for k in RECORD_OWNER if k not in GET_TASKS)
record_sections = tuple(sorted({"record"} | set().union(*(set(SECTIONS[k]) for k in get_kinds))))


class RecordGet(StrictModel):
    entity: Literal[get_kinds]
    id: str = Field(
        min_length=1,
        max_length=512,
        description="Exact ID, e.g. PCSK9, PMID:123, NCT04368728, MONDO:0007750, Q8NBP7, R-HSA-109581 or an InChIKey.",
    )
    sections: list[Literal[record_sections]] = Field(
        default_factory=list,
        max_length=12,
        description="Empty returns the base record; get_capabilities(entity=...) lists sections.",
    )
    sources: list[str] = Field(
        default_factory=list, max_length=12, description="Usually omit: sections select their providers. Explicit source IDs also constrain identity dependencies; section names are not source IDs."
    )
    species: int = Field(default=9606, gt=0, description="NCBI taxon ID; 9606 is human.")
    source_versions: dict[str, str] = Field(
        default_factory=dict, max_length=8, description="Pin releases as {source: version}."
    )
    section_parameters: RecordParameters = Field(
        default_factory=RecordParameters, description="Options keyed by requested section."
    )
    freshness: Freshness = Field(default="cached_if_fresh", description="fresh bypasses the cache.")

    @model_validator(mode="after")
    def entity_sections(self):
        if set(self.sections) - {"record"} - set(SECTIONS[self.entity]):
            from pydantic import ValidationError

            raise ValidationError.from_exception_data(
                type(self).__name__,
                [
                    {
                        "type": "value_error",
                        "loc": ("sections",),
                        "input": None,
                        "ctx": {"error": ValueError("Unsupported entity section")},
                    }
                ],
            )
        return self


RecordGet.model_config["json_schema_extra"] = {
    "allOf": [
        {
            "if": {"properties": {"entity": {"const": kind}}, "required": ["entity"]},
            "then": {"properties": {"sections": {"items": {"enum": ["record", *SECTIONS[kind]]}}}},
        }
        for kind in get_kinds
    ]
}


class CohortReference(StrictModel):
    molecular_profile_id: str = Field(
        min_length=1, max_length=200, description="cBioPortal molecular profile ID."
    )
    sample_list_id: str = Field(min_length=1, max_length=200, description="cBioPortal sample list ID.")


class VariantParameters(StrictModel):
    cbioportal: CohortReference | None = None
    civic: CivicParameters | None = None
    gwas: GeneAnnotationParameters | None = None


variant_sections = ("record", *SECTIONS["variant"])


class VariantEvidence(StrictModel):
    id: str = Field(
        min_length=1,
        max_length=512,
        description="rsID, gene + protein change (PCSK9 R46L), HGVS or chr:pos:ref:alt.",
    )
    assembly: Literal["grch37", "grch38"] | None = Field(
        default=None, description="Genome build for coordinate IDs."
    )
    sections: list[Literal[variant_sections]] = Field(
        default_factory=lambda: ["clinvar", "population", "civic"], max_length=12,
        description="Evidence sections, not source IDs. ClinVar: clinvar; gnomAD: population; CIViC: civic."
    )
    sources: list[str] = Field(
        default_factory=list, max_length=12,
        description="Usually omit; sections select providers and identity dependencies. If restricting: clinvar uses ncbi (not clinvar), population uses gnomad, civic uses civic; dependencies may also be required."
    )
    section_parameters: VariantParameters = Field(
        default_factory=VariantParameters, description="Options keyed by requested section."
    )
    freshness: Freshness = Field(default="cached_if_fresh", description="fresh bypasses the cache.")


# Each analysis has only its meaningful parameters; no arbitrary study parameter bag.
study_fields = {
    "query": {"gene", "type"},
    "cohort": {"gene"},
    "survival": {"gene", "endpoint"},
    "compare": {"gene", "target", "type"},
    "co_occurrence": {"genes"},
    "top_mutated": {"limit"},
    "filter": {"mutated", "amplified", "deleted", "cancer_type", "expression_above", "expression_below"},
}
study_models = []
for analysis, names in study_fields.items():
    fields = {
        k: (StudyRequest.model_fields[k].annotation, deepcopy(StudyRequest.model_fields[k]))
        for k in sorted(names | {"study", "chart"})
    }
    for key in names & {"gene", "target"}:
        fields[key] = (str, Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$"))
    if analysis == "co_occurrence":
        fields["genes"] = (list[str], Field(min_length=2, max_length=10))
    if analysis == "compare":
        fields["type"] = (Literal["expression", "mutations"], "mutations")
    public_analysis = next(name for name, native in STUDY_ANALYSES.items() if native == analysis)
    fields["analysis"] = (Literal[public_analysis], ...)
    study_models.append(
        create_model("Study" + analysis.title().replace("_", ""), __base__=StrictModel, **fields)
    )
StudyAnalysis = Annotated[Union[tuple(study_models)], Field(discriminator="analysis")]  # noqa: UP007 -- runtime-generated union


workflow_names = tuple(WORKFLOWS)


class DossierParameters(RecordParameters):
    cbioportal: CohortReference | None = None


dossier_sections = tuple(
    sorted({"record"} | set().union(*(set(SECTIONS[WORKFLOWS[name][0]]) for name in WORKFLOWS)))
)


class ResearchWorkflow(WorkflowRequest):
    workflow: Literal[workflow_names]
    sections: list[Literal[dossier_sections]] | None = Field(
        default=None, max_length=12, description="Replace the workflow's default sections."
    )
    section_parameters: DossierParameters = Field(
        default_factory=DossierParameters, description="Options keyed by requested section."
    )


class PublicSource(SourceRequest):
    source: Literal[tuple(k for k in ADVANCED | PROFILE_MODELS if k != "study" and released(k))]


MODELS = {
    "search_records": RecordSearch,
    "get_record": RecordGet,
    "search_literature": LiteratureSearch,
    "search_trials": TrialSearch,
    "get_variant_evidence": VariantEvidence,
    "analyze_study": StudyAnalysis,
    "resolve_entity": ResolveRequest,
    "find_related": RelateRequest,
    "build_dossier": ResearchWorkflow,
    "query_source": PublicSource,
}
ADAPTERS = {name: TypeAdapter(model) for name, model in MODELS.items()}
# Lead with domain keywords (clients rank deferred tools by name and
# description), then say when to route elsewhere. Codex truncates plugin tool
# descriptions at 1,000 bytes, including the appended example.
TITLES = {
    "search_records": "Search biomedical records",
    "get_record": "Get record and evidence sections",
    "search_literature": "Search literature",
    "search_trials": "Search clinical trials",
    "get_variant_evidence": "Get variant evidence",
    "analyze_study": "Analyze genomics study",
    "resolve_entity": "Resolve identifiers",
    "find_related": "Find related records",
    "build_dossier": "Build research dossier",
    "query_source": "Query source directly",
}
BASE_DESCRIPTIONS = {
    "search_records": "Search genes, proteins, drugs, diseases, pathways, phenotypes, variants, pharmacogenomics, GWAS, diagnostics, adverse events, studies, patents, or authors. For GWAS associations, set filters.trait to a trait name or ontology ID, or use filters.gene for a mapped gene. Papers: search_literature. Trials: search_trials.",
    "get_record": "Fetch one record by ID with optional evidence sections, e.g. gene expression/eqtl/diseases/druggability, drug label/safety, article fulltext, trial registry status, protein domains/structures. Variants: get_variant_evidence. List an entity's sections with get_capabilities(entity=...).",
    "search_literature": "Search papers across PubMed, Europe PMC, PubTator and LitSense with date, author, journal and article-type filters. no_preprints/open_access require filters.source=europepmc or all; omit them for PubMed. Deduplicates across sources and reports each source's outcome. Read abstracts or full text with get_record(entity=article).",
    "search_trials": "Search clinical trials by condition, intervention, phase, and overall recruitment status. ClinicalTrials.gov also supports a listed-site country filter. Open a trial with its returned lookup_action or an NCT ID.",
    "get_variant_evidence": "Get evidence for one variant (rsID, gene + protein change, HGVS or chr:pos:ref:alt). Defaults: ClinVar, gnomAD population, CIViC. Population supports direct GRCh38 SNVs; other IDs need MyVariant mapping, which may be unreleased. Usually omit sources; select sections=['clinvar'] for ClinVar alone (its source ID is ncbi, not clinvar). Add predictions (AlphaMissense), eve, hotspots, gwas or cbioportal. Ambiguous assembly or transcript is reported, not guessed; predictions keep source and uncertainty.",
    "analyze_study": "Analyze an installed public cancer genomics study: gene_profile, mutation_cohort, survival, compare, co_occurrence, filter_cohort, top_mutated. List installed studies with get_capabilities(source=study); ubi_synthetic is invented demo data. Report sample denominators and exclusions.",
    "resolve_entity": "Map a name, alias or ambiguous identifier to exact species-qualified IDs before joining evidence. Returns candidates when ambiguous; a provider match score alone is not identity. Skip when you already hold an exact ID.",
    "find_related": "List records linked to one record. gene/drug/disease: articles, trials. variant: articles, structure. article: citations, references, recommendations, authors, entities. author: articles. Record attributes are get_record sections, not relations.",
    "build_dossier": "Build a multi-section dossier in one call: verified identity, default record sections and top related papers, with citations and per-source outcomes. Workflows: target_dossier, model_input_bundle (gene), drug_review, disease_landscape, pathway_review, variant_dossier, negative_evidence (bounded literature check; never proves absence). Add sections with get_record.",
    "query_source": "Run a source-specific operation that other tools do not cover, e.g. ChEMBL bioactivities, Ensembl coordinates, PDB structure quality, OmniPath interactions, NCBI Datasets genomes, ncbi-records for GenBank/GEO/SRA. Read get_capabilities(source=...) for operations and params first.",
}

DESCRIPTIONS = {name: example_description(text, name) for name, text in BASE_DESCRIPTIONS.items()}

PUBLIC_PROFILE_DESCRIPTIONS = {
    "search_records": "Search reviewed biomedical records. Drug searches default to ChEMBL compound names "
                      "and disease searches use MONDO disease terms via OLS. Call get_capabilities(entity=...) "
                      "for available sources. Papers: search_literature. Trials: search_trials.",
    "get_record": "Fetch one record and its requested evidence sections. Call get_capabilities(entity=...) "
                  "to see the sections and providers available on this deployment. For trials, use an NCT ID "
                  "or a ClinicalTrials.gov study URL. Read the record, eligibility, locations or arms. "
                  + TRIAL_RESULTS_GUIDANCE,
    "search_literature": "Search reviewed citation metadata with original publication links. Europe PMC supplies "
                         "the open_access and no_preprints filters. "
                         "Call get_capabilities(entity=\"article\") for the source and filter options.",
    "search_trials": "Search trial registry metadata by condition, intervention, phase, recruitment status "
                     "or listed-site country. Use a result's lookup_action to open the same study. "
                     + TRIAL_RESULTS_GUIDANCE,
    "get_variant_evidence": "Get reviewed evidence for one exact variant. Specify the assembly for coordinates. "
                            "When sections are omitted, the service selects the default sections that support "
                            "the supplied identifier and lists any omitted sections under coverage_limits. "
                            "Call get_capabilities(entity=\"variant\") for section and source options.",
    "find_related": "Find articles or trials linked to a verified gene. See get_capabilities(entity=\"gene\") "
                    "for the available relationships.",
    "build_dossier": "Build a bounded research dossier with citations and per-source outcomes. "
                     "Call get_capabilities() for the available workflows and get_capabilities(entity=...) "
                     "for supported sections.",
    "query_source": "Call a reviewed source-specific operation. Use get_capabilities(source=...) to see "
                    "supported operations, argument schemas and content limits.",
}


def tool_description(name):
    from .public_release import active

    if active() and name in PUBLIC_PROFILE_DESCRIPTIONS:
        return example_description(PUBLIC_PROFILE_DESCRIPTIONS[name], name)
    return DESCRIPTIONS[name]


def exposed_tools():
    """Public scientific tools this deployment serves.

    analyze_study is offered only where a study release can answer it: always
    in local development (bundled synthetic demo), and in hosted mode only when
    a non-synthetic release is installed. Execution enforces the same rule
    through the study source availability gate.
    """
    from .public_release import active
    from .studies import public_study_release_configured

    hidden = set() if not active() and public_study_release_configured() else {"analyze_study"}
    return tuple(name for name in MODELS if name not in hidden)


def registered_tools():
    from .utility_contracts import UTILITY_MODELS

    return (*exposed_tools(), *UTILITY_MODELS)


def connector_schema(operation):
    value = schema(operation)
    # Some connectors interpret conditional intersections as opaque inputs.
    # Entity-specific validation remains in the server and discovery schemas.
    if operation in {"get_record", "search_records"}:
        value.pop("allOf", None)
    from .public_release import GRANTS, REVIEWED_ENTITIES, WORKFLOWS, active

    if active() and operation in {"get_record", "search_records"}:
        entity = value["properties"]["entity"]
        entity["enum"] = [name for name in entity["enum"] if name in REVIEWED_ENTITIES]
    if active() and operation in {"get_record", "get_variant_evidence", "build_dossier"}:
        reviewed = {route[4:] for routes in GRANTS.values() for route in routes if route.startswith("get:")}
        sections = value["properties"]["sections"]["items"]
        sections["enum"] = [name for name in sections["enum"] if name in reviewed]
    if active() and operation == "build_dossier":
        workflow = value["properties"]["workflow"]
        workflow["enum"] = [name for name in workflow["enum"] if name in WORKFLOWS]
    if active() and operation == "query_source":
        from .extensions import ExtendedSources

        source = value["properties"]["source"]
        source["enum"] = [name for name in source["enum"]
                          if set(ExtendedSources.advanced_operations(name)) & GRANTS.get(name, frozenset())]
    return value


def routing_text(tools=None):
    tools = set(tools or exposed_tools())
    parts = ["Papers: search_literature.", "Trials: search_trials.", "Variants: get_variant_evidence."]
    if "analyze_study" in tools:
        parts.append("Installed studies: analyze_study.")
    parts += [
        "Other records: search_records, then get_record.",
        "Linked records: find_related.",
        "Multi-section summaries: build_dossier.",
        "Source-specific operations only: query_source.",
    ]
    return " ".join(parts)


def schema(operation):
    from .schema_utils import compact_nullable
    from .utility_contracts import UTILITY_MODELS

    def compact(value):
        if isinstance(value, dict):
            # Enum/const already constrain type. Remove only proven redundant
            # keywords; runtime defaults and validation remain unchanged.
            from jsonschema import Draft202012Validator

            constrained = value.get("enum", [value["const"]] if "const" in value else None)
            redundant_type = (
                constrained is not None
                and "type" in value
                and all(Draft202012Validator({"type": value["type"]}).is_valid(item) for item in constrained)
            )
            return {
                key: compact(item)
                for key, item in value.items()
                if key != "title" and not (key == "type" and redundant_type)
            }
        if isinstance(value, list):
            return [compact(item) for item in value]
        return value

    value = compact(
        UTILITY_MODELS[operation].model_json_schema()
        if operation in UTILITY_MODELS
        else ADAPTERS[operation].json_schema()
    )
    value["type"] = "object"
    return compact_nullable(value, omit_null_defaults=True)


def native_request(operation, model):
    """Translate one public contract to the existing scientific primitive."""
    data = model.model_dump(exclude_none=True)
    if operation in SEARCH_TASKS.values():
        entity = next(k for k, v in SEARCH_TASKS.items() if v == operation)
        return "search", SearchRequest(entity=entity, **data)
    if operation == "search_records":
        return "search", SearchRequest(**data)
    if operation == "get_record":
        return "get", GetRequest(**data)
    if operation == "get_variant_evidence":
        return "get", GetRequest(entity=Entity.variant, **data)
    if operation == "analyze_study":
        analysis = STUDY_ANALYSES[data.pop("analysis")]
        return "query_source", SourceRequest(source="study", operation=analysis, params=data)
    if operation == "build_dossier":
        return "research", WorkflowRequest(**data)
    return NATIVE_OPERATIONS[operation], model


def canonical_action(action):
    action = deepcopy(action)
    params = action.get("arguments", action)
    tool = PUBLIC_TOOLS.get(action.get("tool"), action.get("tool"))
    if "tool" in action:
        action["tool"] = tool
    entity = params.get("entity")
    replacement = (
        SEARCH_TASKS.get(entity)
        if tool == "search_records"
        else GET_TASKS.get(entity)
        if tool == "get_record"
        else None
    )
    if replacement:
        action["tool"] = replacement
        params.pop("entity", None)
        if replacement == "get_variant_evidence":
            params.pop("species", None)
            if not params.get("source_versions"):
                params.pop("source_versions", None)
    return action


@cache
def action_validator(tool):
    from jsonschema import Draft202012Validator

    return Draft202012Validator(schema(tool))


def validated_action(action):
    """Canonicalize a service request and reject executable/schema extensions."""
    from pydantic import ValidationError

    from .errors import ResearchError
    from .utility_contracts import ReadResourceRequest

    try:
        if not isinstance(action, dict) or set(action) != {"tool", "arguments"}:
            raise ValueError
        if not isinstance(action["tool"], str) or not isinstance(action["arguments"], dict):
            raise TypeError
        value = canonical_action(action)
        if value["tool"] == "read_evidence":
            from .recovery import parse_uri

            parse_uri(ReadResourceRequest.model_validate(value["arguments"]).uri)
        else:
            ADAPTERS[value["tool"]].validate_python(value["arguments"])
        if not action_validator(value["tool"]).is_valid(value["arguments"]):
            raise ValueError
        return value
    except (KeyError, TypeError, ValueError, ValidationError, ResearchError):
        # Never include the rejected operation, argument names or source text.
        raise ResearchError("invalid_output", "The service generated an invalid follow-up request.") from None


def operation_map():
    """Complete mapping of primitives to their single advertised owner."""
    rows = []
    for kind, sources in SEARCH_SOURCES.items():
        if sources:
            rows.append(
                {
                    "primitive": f"search/{kind}",
                    "tool": SEARCH_TASKS.get(kind, "search_records"),
                    "sources": sources,
                    "handler": "ResearchService.search",
                }
            )
    for kind, source in RECORD_OWNER.items():
        for section, owner in {"record": source, **NATIVE_SECTIONS[kind]}.items():
            rows.append(
                {
                    "primitive": f"get/{kind}/{section}",
                    "tool": GET_TASKS.get(kind, "get_record"),
                    "sources": [owner],
                    "identity_dependencies": sorted(SECTION_DEPENDENCIES.get((kind, section), set())),
                    **(
                        {
                            "conditional_identity_dependencies": {
                                "mygene": "Entrez inputs or composed gene enrichment"
                            }
                        }
                        if kind == "gene" and owner == "gtex"
                        else {
                            "conditional_identity_dependencies": {
                                "myvariant": "Non-protein identifiers require one exact allele and one gene/protein change"
                            }
                        }
                        if kind == "variant" and section == "civic"
                        else {}
                    ),
                    "handler": "ResearchService.get",
                }
            )
    for kind, relations in RELATIONS.items():
        for relation in relations:
            rows.append(
                {
                    "primitive": f"relate/{kind}/{relation}",
                    "tool": "find_related",
                    "handler": "ResearchService.relate",
                }
            )
    for source in ADVANCED | PROFILE_MODELS:
        default_operations = ADVANCED.get(source, ())
        profile_operations = PROFILE_MODELS.get(source, {})
        for operation in sorted(set(default_operations) | set(profile_operations)):
            rows.append(
                {
                    "primitive": f"source/{source}/{operation}",
                    "tool": "analyze_study" if source == "study" else "query_source",
                    "sources": [source],
                    "handler": "ResearchService.source",
                    **({"release_profile": "public-research-v1"} if operation in profile_operations else {}),
                }
            )
    for workflow in WORKFLOWS:
        rows.append(
            {
                "primitive": f"workflow/{workflow}",
                "tool": "build_dossier",
                "public_workflow": workflow,
                "handler": "ResearchService.research",
            }
        )
    return rows


SCHEMA_RESOURCE = "biomedmcp://schemas/records/"


def public_capabilities(value):
    import os
    import re

    value = deepcopy(value)
    value["schema_version"] = "1.0"
    revision = os.getenv("UBI_BUILD_REVISION", "")
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        value["build_revision"] = revision
    if "canonical_routes" in value:
        value["canonical_routes"] = [canonical_action(route) for route in value["canonical_routes"]]
    exposed = exposed_tools()
    if value.get("source") == "study":
        # Large field schemas are served as resources, not inlined in context.
        value["record_schema_resources"] = {
            "study_metadata": SCHEMA_RESOURCE + "study",
            "study_measurements": SCHEMA_RESOURCE + "study",
            "study_mutation_profile": SCHEMA_RESOURCE + "study",
            "study_derived": SCHEMA_RESOURCE + "study_derived",
        }
        value["operations"] = []
        if "analyze_study" in exposed:
            value.setdefault("canonical_routes", []).append(
                {"tool": "analyze_study", "analyses": list(STUDY_ANALYSES)}
            )
        else:
            value["route_status"] = "unavailable"
            value["route_reason"] = value.get("reason") or "No public study release is configured for this deployment."
            value["canonical_routes"] = [
                route for route in value.get("canonical_routes", []) if route.get("tool") != "analyze_study"
            ]
    if value.get("source") == "gnomad":
        value["identity_coverage"] = (
            "Configured gnomAD supports direct GRCh38 SNV coordinates with assembly=grch38. "
            "Other identifiers, including gene/protein changes, need a MyVariant mapping that may be unreleased. "
            "A configured provider does not imply every identifier route is available."
        )
        value["record_schema_resources"] = {"variant_population": SCHEMA_RESOURCE + "variant"}
        value["record_validation"] = (
            "The field schema describes population records. Production validators also enforce allele identity, frequency arithmetic, missingness, source-input hashes, input pointers and outcomes. Bounded views can omit ancestry rows; recover the acquired snapshot using its evidence resources."
        )
    if value.get("source") == "gtex":
        value["record_schema_resources"] = {
            "expression": SCHEMA_RESOURCE + "expression",
            "qtl": SCHEMA_RESOURCE + "qtl",
        }
        value["record_validation"] = (
            "Gene median/tissue expression and five public QTL assertions have separate field schemas. QTL covers single-tissue eQTL/sQTL, eQTL MetaSoft and dynamic eQTL/sQTL gene sections. Production validators enforce qualified gene/allele/release, prefilter source hashes/page/row pointers, paired counts and retained dynamic sQTL gene/intron inputs. A dynamic release is labeled acquisition scope when absent from its source row. MetaSoft posterior and p-values remain distinct. Record and paired-value counts do not establish unique participants or missing measurements. Bounded arrays can be recovered through acquired evidence resources; preserve alignment within one snapshot."
        )
    if value.get("source") == "interpro":
        value["scientific_interpretation"] = (
            "Protein domains sections retain typed InterPro entries, verified accession/species/length, fragments, observed release and scoped get actions. Families/sites are not renamed domains. Variant structure maps predicted fragment overlaps and preserves partial failures; identical sequence releases and experimental variant effects are not established. See docs/interpro-matches.md."
        )
    if value.get("source") == "complexportal":
        value["scientific_interpretation"] = (
            "Free-text search hits are discovery, not membership counts. The complexes section verifies an exact UniProt participant and matching complex/participant species. Unknown species and isoform-only candidates remain unqualified. Source flags and nullable stoichiometry text do not establish experimental binding. Scoped get actions preserve raw offsets despite filtering/duplicates, with a 1000-candidate bound. Totals and sequence fingerprints are checked across continuation; search ordering/release remains time-dependent. See docs/complex-membership.md."
        )
    if value.get("source") == "reactome":
        value["scientific_interpretation"] = (
            "Search returns individual Pathway text matches with forced human/type filters and scoped continuation. Gene memberships use resolved symbols and explicit species through the UniProt mapping resource. Pathway events include subpathways and reactions; the genes section retains physical participants/reference entities, not an inferred gene list or pairwise interactions. Disease pathways are literal annotation text matches, not verified ontology/mechanistic associations. Diagrams return layout JSON or checked external image locators; current URLs are mutable, SVG remains untrusted, and omitted JSON fields use acquired evidence recovery. See docs/reactome-contracts.md."
        )
    if isinstance(value.get("sections"), dict) and value.get("entity") in SECTIONS:
        # Entity discovery lists the same released sections as the schemas.
        advertised = set(SECTIONS[value["entity"]])
        for key in ("sections", "section_dependencies", "section_guidance", "section_source_choices"):
            if isinstance(value.get(key), dict):
                value[key] = {name: item for name, item in value[key].items() if name in advertised}
    if "workflows" in value:
        value["workflows"] = list(workflow_names)
    if "schemas" in value:
        kind = value["entity"]
        names = set()
        if SEARCH_SOURCES.get(kind):
            names.add(SEARCH_TASKS.get(kind, "search_records"))
        if kind in RECORD_OWNER:
            names.add(GET_TASKS.get(kind, "get_record"))
        value["schemas"] = {name: connector_schema(name) for name in sorted(names)}
    if value.get("source") == "ncbi-records" or value.get("entity") == "sequence":
        from .source_licensing import availability

        available, reason = availability("ncbi-records")
        value["route_status"] = "available" if available else "unavailable"
        if reason:
            value["route_reason"] = reason
    if value.get("entity") == "study" and "analyze_study" not in exposed:
        value["route_status"] = "unavailable"
        value["route_reason"] = "No public study release is configured for this deployment."
    if value.get("entity") == "gwas" or value.get("source") == "gwas":
        value["identifier_guidance"] = {
            "trait": "Use free text to discover trait candidates. Set filters.trait to a returned ontology ID to search associations.",
            "gene": "Use filters.gene for mapped gene associations.",
            "study": "Use get_record with a GCST study accession.",
            "association": "Use get_record with a numeric GWAS Catalog association ID.",
        }
    value["routing"] = routing_text(exposed)
    from .utility_contracts import UTILITY_DESCRIPTIONS

    descriptions = {name: tool_description(name) for name in DESCRIPTIONS} | UTILITY_DESCRIPTIONS
    from .public_release import SCOPE, active, capabilities

    value["tools"] = [{"name": name, "description": SCOPE + " " + descriptions[name] if active() else descriptions[name]}
                      for name in registered_tools()]
    if active():
        capabilities(value)
    return value
