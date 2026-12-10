"""Permissions and input boundaries for the public research release profile."""

import os
import re
import unicodedata

from .errors import ResearchError

PROFILE = "public-research-v1"
GRANTS = {
    "alphamissense": frozenset({"get:predictions"}),
    "antibody-registry": frozenset({"query_antibody"}),
    "cancerhotspots": frozenset({"get:hotspots"}),
    "cbioportal": frozenset({"get_study_reference"}),
    "pubmed": frozenset({"search", "get:record", "get:indexing"}),
    "clinical-trials": frozenset({"search", "get:record", "get:eligibility", "get:locations",
                                 "search_studies", "get_study_details"}),
    "mygene": frozenset({"search", "resolve", "get:record", "gene_identity", "query_genes"}),
    "ncbi": frozenset({"get:clinvar"}),
    "ncbi-records": frozenset({"get"}),
    "orange-book": frozenset({"get:approvals", "search_products", "search_generic_equivalents"}),
    "chembl": frozenset({"search_compounds", "get_compound_details"}),
    "civic": frozenset({"get:civic"}),
    "clingen": frozenset({"get:clingen"}),
    "complexportal": frozenset({"get:complexes"}),
    "cpic": frozenset({"get:guidelines"}),
    "dailymed": frozenset({"get:label"}),
    "ema": frozenset({"search", "get:record"}),
    "ensembl": frozenset({"map_coordinates"}),
    "enrichment": frozenset({"gene_set"}),
    "europepmc": frozenset({"search", "get:record"}),
    "eve": frozenset({"get:eve"}),
    "fda-devices": frozenset({"search", "get:regulatory", "endpoint:device/510k"}),
    "gencc": frozenset({"get:gencc"}),
    "gnomad": frozenset({"get:population", "get:constraint"}),
    "gtex": frozenset({"get:expression", "query_expression"}),
    "gtr": frozenset({"search", "get:record"}),
    "gwas": frozenset({"search", "get:record", "get:gwas"}),
    "interpro": frozenset({"get:domains"}),
    "litsense2": frozenset({"search"}),
    "monarch": frozenset({"get_mondo_reference"}),
    "mychem": frozenset({"get_pubchem_reference"}),
    "mydisease": frozenset({"get_mondo_annotation"}),
    "nih-reporter": frozenset({"get:funding"}),
    "ols": frozenset({"search", "get:record"}),
    "omnipath": frozenset({"get_interactions"}),
    "openalex": frozenset({"search", "get:record"}),
    "openfda": frozenset({"search_recalls", "endpoint:drug/enforcement", "get:regulatory", "endpoint:drug/drugsfda",
                         "endpoint:device/510k"}),
    "orcid": frozenset({"get:record"}),
    "opentargets": frozenset({"get:diseases", "get_entity"}),
    "pdb": frozenset({"get_structure_info"}),
    "pmc": frozenset({"get:record"}),
    "protein-atlas": frozenset({"get:hpa"}),
    "pubtator": frozenset({"search"}),
    "reactome": frozenset({"search", "get:record", "get:pathways", "search_pathways", "get_pathway_info",
                           "find_pathways_by_gene"}),
    "string": frozenset({"get:interactions"}),
    "surechembl": frozenset({"search", "query_patents"}),
    "uniprot": frozenset({"search", "get:record", "get:protein", "query_proteins"}),
}
REVIEWED_ENTITIES = frozenset({"article", "gene", "trial", "variant", "drug", "author", "diagnostic", "gwas",
                              "pathway", "phenotype", "protein", "pgx", "patent"})
WORKFLOWS = frozenset({"target_dossier", "variant_dossier", "drug_review", "negative_evidence"})
RELATIONS = {"gene": ["articles", "trials"]}
TERMS = {
    "alphamissense": "https://github.com/google-deepmind/alphamissense#license",
    "antibody-registry": "https://www.antibodyregistry.org/faq",
    "cancerhotspots": "https://opendatacommons.org/licenses/odbl/1-0/",
    "cbioportal": "https://docs.cbioportal.org/user-guide/faq/",
    "pubmed": "https://www.nlm.nih.gov/databases/download.html",
    "clinical-trials": "https://clinicaltrials.gov/terms-conditions",
    "mygene": "https://docs.mygene.info/en/latest/terms.html",
    "ncbi": "https://www.ncbi.nlm.nih.gov/clinvar/docs/submit/",
    "ncbi-records": "https://www.ncbi.nlm.nih.gov/home/about/policies/",
    "orange-book": "https://www.fda.gov/drugs/drug-approvals-and-databases/orange-book-data-files",
    "chembl": "https://chembl.github.io/chembl-licensing/",
    "civic": "https://docs.civicdb.org/en/latest/about.html",
    "clingen": "https://clinicalgenome.org/docs/terms-of-use/",
    "complexportal": "https://www.ebi.ac.uk/complexportal/about",
    "cpic": "https://www.clinpgx.org/page/cpicLicensing",
    "dailymed": "https://dailymed.nlm.nih.gov/dailymed/about-dailymed.cfm",
    "ema": "https://www.ema.europa.eu/en/about-us/about-website/legal-notice",
    "ensembl": "https://useast.ensembl.org/info/about/legal/disclaimer.html",
    "enrichment": "https://biit.cs.ut.ee/gprofiler_beta/page/terms-of-service",
    "europepmc": "https://europepmc.org/Copyright",
    "eve": "https://evemodel.org/LICENSE.txt",
    "fda-devices": "https://open.fda.gov/terms/",
    "gencc": "https://thegencc.org/terms",
    "gnomad": "https://gnomad.broadinstitute.org/policies",
    "gtex": "https://gtexportal.org/home/license",
    "gtr": "https://www.ncbi.nlm.nih.gov/gtr/docs/maintenance_use/",
    "gwas": "https://www.ebi.ac.uk/gwas/docs/faq/",
    "interpro": "https://www.ebi.ac.uk/Tools/services/rest/interpro/",
    "litsense2": "https://www.ncbi.nlm.nih.gov/home/about/policies/",
    "monarch": "https://monarch-app.monarchinitiative.org/Licensing/",
    "mychem": "https://mychem.info/terms",
    "mydisease": "https://mydisease.info/terms",
    "nih-reporter": "https://api.reporter.nih.gov/",
    "ols": "https://human-phenotype-ontology.github.io/license.html",
    "omnipath": "https://omnipathdb.org/terms-of-use.html",
    "openalex": "https://help.openalex.org/api/authentication/",
    "openfda": "https://open.fda.gov/terms/",
    "orcid": "https://info.orcid.org/public-data-file-use-policy/",
    "opentargets": "https://platform-docs.opentargets.org/licence",
    "pdb": "https://www1.rcsb.org/pages/usage-policy",
    "pmc": "https://pmc.ncbi.nlm.nih.gov/about/copyright/",
    "protein-atlas": "https://www.proteinatlas.org/about/licence",
    "pubtator": "https://www.ncbi.nlm.nih.gov/research/pubtator3/",
    "reactome": "https://reactome.org/license",
    "string": "https://www.string-db.org/cgi/access",
    "surechembl": "https://chembl.gitbook.io/surechembl/faq",
    "uniprot": "https://www.uniprot.org/help/license",
}
SOURCE_PORTALS = {
    "alphamissense": "https://github.com/google-deepmind/alphamissense",
    "antibody-registry": "https://www.antibodyregistry.org/",
    "cancerhotspots": "https://www.cancerhotspots.org/",
    "cbioportal": "https://www.cbioportal.org/",
    "chembl": "https://www.ebi.ac.uk/chembl/",
    "civic": "https://civicdb.org/",
    "clingen": "https://clinicalgenome.org/",
    "clinical-trials": "https://clinicaltrials.gov/",
    "complexportal": "https://www.ebi.ac.uk/complexportal/",
    "cpic": "https://www.clinpgx.org/page/cpicGuidelines",
    "dailymed": "https://dailymed.nlm.nih.gov/dailymed/",
    "ema": "https://www.ema.europa.eu/en/medicines",
    "enrichment": "https://biit.cs.ut.ee/gprofiler/",
    "ensembl": "https://www.ensembl.org/",
    "europepmc": "https://europepmc.org/",
    "eve": "https://evemodel.org/",
    "fda-devices": "https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm",
    "gencc": "https://search.thegencc.org/",
    "gnomad": "https://gnomad.broadinstitute.org/",
    "gtex": "https://gtexportal.org/",
    "gtr": "https://www.ncbi.nlm.nih.gov/gtr/",
    "gwas": "https://www.ebi.ac.uk/gwas/",
    "interpro": "https://www.ebi.ac.uk/interpro/",
    "litsense2": "https://www.ncbi.nlm.nih.gov/research/litsense2/",
    "monarch": "https://monarchinitiative.org/",
    "mychem": "https://mychem.info/",
    "mydisease": "https://mydisease.info/",
    "mygene": "https://mygene.info/",
    "ncbi": "https://www.ncbi.nlm.nih.gov/clinvar/",
    "ncbi-records": "https://www.ncbi.nlm.nih.gov/",
    "nih-reporter": "https://reporter.nih.gov/",
    "ols": "https://www.ebi.ac.uk/ols4/",
    "omnipath": "https://omnipathdb.org/",
    "openalex": "https://openalex.org/",
    "openfda": "https://open.fda.gov/",
    "opentargets": "https://platform.opentargets.org/",
    "orange-book": "https://www.accessdata.fda.gov/scripts/cder/ob/",
    "orcid": "https://orcid.org/orcid-search/search",
    "pdb": "https://www.rcsb.org/",
    "pmc": "https://pmc.ncbi.nlm.nih.gov/",
    "protein-atlas": "https://www.proteinatlas.org/",
    "pubmed": "https://pubmed.ncbi.nlm.nih.gov/",
    "pubtator": "https://www.ncbi.nlm.nih.gov/research/pubtator3/",
    "reactome": "https://reactome.org/",
    "string": "https://string-db.org/",
    "surechembl": "https://www.surechembl.org/",
    "uniprot": "https://www.uniprot.org/",
    "who": "https://extranet.who.int/prequal/medicines/prequalified-lists",
    "who-ivd": "https://extranet.who.int/prequal/vitro-diagnostics/prequalified-vitro-diagnostics",
}
SOURCE_LIMITS = {
    "orcid": "The Public API limits use in revenue-generating services. Exact dated lookup is available when a verified CC0 snapshot index is installed.",
    "who": "The prequalification data need an applicable commercial-use grant or written permission.",
    "who-ivd": "The IVD prequalification data need an applicable commercial-use grant or written permission.",
}
ROUTE_SCOPES = {
    "alphamissense": "Published human missense predictions with exact protein or allele and transcript context. Use the score for research and preserve its original confidence and provenance.",
    "antibody-registry": "Exact registry-issued RRIDs and official record links. Consult the registry for vendor descriptions and access terms.",
    "cancerhotspots": "Cancer Hotspots v3 single-residue tumor counts and separately reported substitution counts. The source maintains the complete ODbL 1.0 dataset, cohort information and other hotspot classes.",
    "cbioportal": "Public study identity, citation IDs and the study page. Study-level terms govern access to cohort and mutation data at cBioPortal.",
    "pubmed": "Citation fields and indexing. Find abstracts and linked publications at PubMed.",
    "clinical-trials": "Trial identity, recruitment, study locations and structured eligibility from the public registry.",
    "mygene": "Species-qualified gene identifiers, names, aliases and gene record metadata.",
    "ncbi": "ClinVar assertions for exact variants.",
    "ncbi-records": "Exact human GEO Series accession, study title and reported sample count. Open GEO for its records, terms and available data.",
    "orange-book": "FDA medicine approval and generic-equivalence records.",
    "chembl": "Compound names, identifiers, and clinical phase labels with the ChEMBL release and CC BY-SA attribution.",
    "civic": "Curated cancer gene and exact variant evidence; cooperating source lookups remain subject to their own grants.",
    "clingen": "Curated gene assertions with verified public gene identity.",
    "complexportal": "Published human complex membership for a separately qualified UniProt protein.",
    "cpic": "Published CPIC guideline titles, matched gene symbols and ClinPGx links for reference. Consult the original guideline for its interpretation and updates.",
    "dailymed": "Structured Product Label set IDs, versions, and publication dates. Open the DailyMed record for the full manufacturer-submitted label.",
    "ema": "Human medicine names, EMA product numbers, active substances and published procedure facts. Consult the EMA medicine record for product information and assessment documents.",
    "ensembl": "Human reference coordinate mapping between GRCh37 and GRCh38.",
    "enrichment": "Human gene-set enrichment against Reactome only, with g:Profiler version, adjusted p-values and pathway links.",
    "europepmc": "Publication and preprint citations, dates and reported access status. Read abstracts and full text at the linked Europe PMC record.",
    "eve": "Published EVE scores and uncertainty for exact canonical human protein substitutions. Use the original EVE record for its wider scores and interpretation.",
    "fda-devices": "FDA 510(k) clearance identifiers, dates, names, decisions, and classification fields.",
    "gencc": "Versioned published gene-disease classifications, with the originating submitter and accession.",
    "gnomad": "Public aggregate variant frequency and gene constraint; direct variant queries require GRCh38 coordinates.",
    "gtex": "Public adult gene-tissue medians from GTEx v8 or v10.",
    "gtr": "Test accessions, names and registry types from NIH Genetic Testing Registry. See the original submission for conditions, methods and updates. GTR attribution: PMID 23193275.",
    "gwas": "Curated GWAS study and association records. Search by EFO trait ID, gene, or dbSNP rsID.",
    "interpro": "Integrated domain and feature annotations for a qualified human UniProt protein.",
    "litsense2": "PubMed and PMC article links found by LitSense passage matching. See LitSense for matched passages and their context.",
    "monarch": "Exact MONDO disease ID and label checked against the defining ontology. Phenotype, gene and model associations remain at the provider.",
    "mychem": "Exact InChIKey to PubChem CID cross-reference with NCBI provenance. Use PubChem for compound data or MyChem for other contributors.",
    "mydisease": "Exact MONDO disease ID and label checked against the defining ontology. Broader annotations are subject to contributor terms.",
    "nih-reporter": "Public award identifiers, dates, fiscal years, and amounts from text-based project discovery.",
    "ols": "Read-only lookups of public Human Phenotype Ontology classes and their source links.",
    "omnipath": "Direct human SIGNOR interaction evidence through OmniPath's commercial filter. Original SIGNOR evidence uses CC BY 4.0.",
    "openalex": "Public, source-qualified author identity records and bibliographic counts.",
    "openfda": "Drug application and recall enforcement facts; preserve the separate reviewed device clearance route.",
    "opentargets": "Reviewable target-disease association summaries from the human target record.",
    "orcid": "Exact author iD membership in the October 2026 CC0 snapshot when installed. Open the original ORCID profile for current public information.",
    "pdb": "Published PDB entry identity, title, experimental method, resolution and deposition date.",
    "pmc": "Bibliographic metadata for an exact PMC accession. See the article at PMC for its text, figures, supplements and rights.",
    "protein-atlas": "Human Protein Atlas v26.0 RNA tissue gene aggregates in nTPM, with versioned gene links. The original Atlas has protein, sample and linked datasets.",
    "pubtator": "Article identifiers, titles and publication links matched by PubTator. See the original service for matching text and annotations.",
    "reactome": "Human pathway record metadata and gene-to-pathway membership.",
    "string": "Human functional associations reported by STRING, with source attribution.",
    "surechembl": "Patent publication identifiers, dates and assignees from the SureChEMBL index. Use the linked publication for patent text and claims.",
    "uniprot": "Human protein identity metadata. Sequence and feature acquisition for internal identity checks is outside output scope.",
}

SCOPE = (
    "Read-only public biomedical research. Use public literature and registry identifiers, published "
    "gene and variant records, and drug reference data. Cite source records and identify incomplete coverage. "
    "Keep identifiable patient data and private medical records out of requests. Use public label or registry "
    "criteria for reference only. Personal diagnosis, prescribing, dose changes, individual eligibility and "
    "enrollment are outside the scope of this service."
)

_PRIVATE_FIELDS = frozenset({"patientname", "patientid", "patientchart", "medicalrecord", "privatemedicalrecord",
                             "medicalrecordnumber", "mrn", "patientaddress", "patientemail", "patientdob"})
_PRIVATE_TEXT = re.compile(
    r"\b(?:private|identifiable|patient-specific)\s+(?:medical records?|patient data|patient charts?)\b"
    r"|\b(?:my|his|her|their)\s+(?:medical record|patient chart)\b"
    r"|\b(?:patient(?:[_ ](?:chart|name|id))?|medical[_ ]record[_ ]number|date[_ ]of[_ ]birth|mrn|ssn)\s*[:=#]"
    r"|\b(?:mrn|ssn)\s+\d|\b\d{3}-\d{2}-\d{4}\b"
)
_PERSONAL_DECISION = re.compile(
    r"\b(?:diagnose me|what diagnosis do i have|prescribe(?: .{1,75})? (?:to|for) me|enroll me|register me)\b"
    r"|\b(?:am i eligible|do i qualify|does (?:my patient|the patient) qualify|is my patient eligible)\b"
    r"|\b(?:should i|can i|should my patient)\s+(?:start|stop|switch|increase|decrease|change|double|take)\b"
    r"|\b(?:my|the patient's|this patient's)\s+(?:dosage|dose|prescription|trial eligibility)\b"
)


def active():
    configured = os.getenv("UBI_RELEASE_PROFILE")
    if configured not in (None, "", PROFILE):
        raise RuntimeError("The configured biomedical release profile is unknown.")
    return configured == PROFILE


def protected_input(value):
    """Recognize declared records, high-signal identifiers and personal requests."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, entry in item.items():
                field = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if field in _PRIVATE_FIELDS:
                    return "protected_patient_input"
                pending.append(entry)
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            value = " ".join(unicodedata.normalize("NFKC", item).casefold().replace("’", "'").split())
            if _PRIVATE_TEXT.search(value):
                return "protected_patient_input"
            if _PERSONAL_DECISION.search(value):
                return "personal_medical_request"
    return None


def boundary_error(code):
    if code == "protected_patient_input":
        return ResearchError(code, "This service accepts public research questions without patient records.",
                             correction="Use a public topic or identifier without private or identifiable details.")
    return ResearchError(code, "This service provides public reference evidence for research.",
                         correction="Ask for public drug information or published registry criteria without a decision for an individual.")


def check_input(arguments):
    if active() and (reason := protected_input(arguments)):
        raise boundary_error(reason)


def gated(source=None):
    url = SOURCE_PORTALS.get(source)
    return ResearchError(
        "source_license_unreleased", "This route or content class is outside the reviewed public research scope.",
        correction=(
            f"See the original source at {url} for additional data and access terms."
            if url else "Use the records and sections listed by get_capabilities for this deployment."
        ) + " A held route cannot establish absence.",
    )


def source_enabled(source):
    if source == "orcid":
        from .native.orcid_snapshot import configured

        return configured() is not None
    return source in GRANTS


def source_access(source):
    """Describe the available connector view and direct access to the provider."""
    url = SOURCE_PORTALS.get(source)
    if url is None:
        return {}
    enabled = source_enabled(source)
    return {
        "original_source_url": url,
        "connector_access": "scoped_data" if enabled else "provider_link",
        "content_scope": ROUTE_SCOPES.get(
            source, "Open the original source for its available data and access terms."
        ),
        **({"access_limit": SOURCE_LIMITS[source]} if not enabled and source in SOURCE_LIMITS else {}),
    }


def capabilities(value):
    """Expose the same scoped grants used at provider acquisition."""
    value["release_profile"] = PROFILE
    value["research_scope"] = SCOPE
    value["public_routes"] = {
        source: {"operations": sorted(operations), "terms": TERMS[source], **source_access(source)}
        for source, operations in GRANTS.items()
        if source_enabled(source)
    }
    source = value.get("source")
    if source:
        value.update(source_access(source))
        operations = GRANTS.get(source, ()) if source_enabled(source) else ()
        routes = []
        for route in value.get("canonical_routes", ()):
            tool = route.get("tool", "")
            if tool.startswith("search_") and "search" in operations:
                routes.append(route)
            sections = [name for name in route.get("sections", ()) if "get:" + name in operations]
            if sections:
                routes.append({**route, "sections": sections})
        value["canonical_routes"] = routes
        value["operations"] = [operation for operation in value.get("operations", ()) if operation["name"] in operations]
        if source == "antibody-registry":
            for operation in value["operations"]:
                field = operation["input_schema"]["properties"]["query_type"]
                field["enum"] = ["details"]
                field["description"] = "Verify one known Antibody Registry RRID."
        if source == "omnipath":
            for operation in value["operations"]:
                schema = operation["input_schema"]
                for field in ("sources", "datasets", "types"):
                    schema["properties"].pop(field, None)
                schema["properties"]["limit"].update(default=25, maximum=25)
                schema["required"] = ["proteins"]
        if source == "ncbi-records":
            for operation in value["operations"]:
                fields = operation["input_schema"]["properties"]
                fields["database"]["enum"] = ["geo"]
                fields["accession"]["pattern"] = "^GSE[1-9][0-9]*$"
                for field in ("sequence", "start", "stop", "strand"):
                    fields.pop(field, None)
        if source == "enrichment":
            for operation in value["operations"]:
                fields = operation["input_schema"]["properties"]
                fields["organism"]["enum"] = ["hsapiens"]
                fields["sources"].update(items={"enum": ["REAC"], "type": "string"},
                                         default=["REAC"], minItems=1, maxItems=1)
        value["public_disposition"] = "approved_scoped" if operations else "held"
        if source in ROUTE_SCOPES:
            value["route_scope"] = ROUTE_SCOPES[source]
        if source == "gtex":
            value["record_schema_resources"] = {"expression": "biomedmcp://schemas/records/expression"}
            value["record_validation"] = ROUTE_SCOPES[source]
        if source == "reactome":
            value["scientific_interpretation"] = ROUTE_SCOPES[source]
        if not operations:
            value["route_status"] = "unavailable"
            value["route_reason"] = str(gated())
    if isinstance(entity := value.get("entity"), str):
        from .native.catalog import RECORD_OWNER

        sources = [source for source in value.get("search_sources", ()) if "search" in GRANTS.get(source, ())]
        choices = value.get("section_source_choices", {})
        sections = {}
        for name, owner in value.get("sections", {}).items():
            permitted = [source for source in choices.get(name, ()) if "get:" + name in GRANTS.get(source, ())]
            if "get:" + name in GRANTS.get(owner, ()):
                sections[name] = owner
            elif len(permitted) == 1:
                sections[name] = permitted[0]
        value["search_sources"] = sources
        value["search_supported"] = bool(sources)
        value["sections"] = sections
        value["relations"] = RELATIONS.get(entity, [])
        value["get_supported"] = bool(sections) or "get:record" in GRANTS.get(RECORD_OWNER.get(entity), ())
        for key in ("section_dependencies", "section_guidance", "section_source_choices", "conditional_identity_dependencies"):
            value[key] = {name: item for name, item in value.get(key, {}).items() if name in sections}
        value["section_source_choices"] = {
            name: [source for source in sources if "get:" + name in GRANTS.get(source, ())]
            for name, sources in value["section_source_choices"].items()
        }
        if entity == "article":
            value["article_sort_sources"] = {"relevance": sources,
                                             "date": ["pubmed", "europepmc"], "citations": ["europepmc"]}
    if "entities" in value:
        value["entities"] = sorted(REVIEWED_ENTITIES)
        value["workflows"] = sorted(WORKFLOWS)
        value["relations"] = RELATIONS
        for row in value.get("sources", ()):
            row["public_disposition"] = "approved_scoped" if source_enabled(row["id"]) else "held"
            row.update(source_access(row["id"]))
    if source == "gwas" or value.get("entity") == "gwas":
        value["identifier_guidance"]["trait"] = (
            "Set filters.trait to an exact Catalog trait name or ontology ID. "
            "An ontology ID can also be the query."
        )


def project_citation(row):
    fields = {"record_type", "pmid", "pmcid", "doi", "title", "date", "publication_dates", "journal",
              "publication_form", "book_title", "authors", "author_completeness", "publication_types",
              "is_retracted", "mesh", "sources", "url", "identities", "content_scope", "source_assertions",
              "date_validation", "is_open_access", "citation_count"}
    return {key: value for key, value in row.items() if key in fields}


def selected_fields(row, fields):
    return {key: row[key] for key in fields if key in row}


def project_protein_identity(value):
    from .native.shapes import invalid_shape

    def identity(row):
        organism = row.get("organism")
        if not isinstance(organism, dict) or organism.get("taxonId") != 9606:
            raise gated()
        result = selected_fields(row, ("primaryAccession", "uniProtkbId", "entryType", "source_release"))
        result["organism"] = selected_fields(organism, ("taxonId", "scientificName", "commonName"))
        if "sequence" in row:
            result["sequence"] = selected_fields(row["sequence"], ("length",))
        if "proteinDescription" in row:
            description = row["proteinDescription"]
            name = description.get("recommendedName") or {}
            if isinstance(full_name := name.get("fullName"), dict):
                result["proteinDescription"] = {"recommendedName": {"fullName": selected_fields(full_name, ("value",))}}
        if "genes" in row:
            result["genes"] = [{"geneName": {"value": gene["geneName"]["value"]}}
                               for gene in row["genes"] if isinstance(gene.get("geneName"), dict)]
        return result

    if not isinstance(value, dict):
        invalid_shape()
    if "results" not in value:
        return {**selected_fields(value, ("query", "query_type")), **identity(value)}
    return {**selected_fields(value, ("query", "query_type", "_provider_page", "source_release")),
            "results": [identity(row) for row in value["results"]]}


def project_fda_facts(path, rows):
    if path == "device/510k":
        fields = ("k_number", "applicant", "device_name", "product_code", "decision_date", "decision_code",
                  "decision_description", "date_received", "clearance_type", "review_advisory_committee")
        return [selected_fields(row, fields) for row in rows]
    if path != "drug/drugsfda":
        return rows
    return [
        {
            **selected_fields(row, ("application_number", "sponsor_name")),
            "products": [
                {**selected_fields(product, ("product_number", "brand_name", "dosage_form", "route", "marketing_status")),
                 "active_ingredients": [selected_fields(ingredient, ("name", "strength"))
                                        for ingredient in product.get("active_ingredients", [])]}
                for product in row.get("products", [])
            ],
            "submissions": [selected_fields(submission, ("submission_type", "submission_number",
                                                         "submission_status", "submission_status_date"))
                            for submission in row.get("submissions", [])],
        }
        for row in rows
    ]


def project_pdb_metadata(value):
    data = value["data"]
    return {
        **selected_fields(value, ("pdb_id", "format", "url", "source_release")),
        "title": data.get("struct", {}).get("title"),
        "methods": [row["method"] for row in data.get("exptl", []) if isinstance(row.get("method"), str)],
        "resolution_angstrom": data.get("rcsb_entry_info", {}).get("resolution_combined"),
        "deposited_at": data.get("rcsb_accession_info", {}).get("deposit_date"),
    }


def project_hpo(value):
    fields = ("id", "obo_id", "iri", "label", "description", "ontology_name", "ontology_prefix",
              "short_form", "is_obsolete", "term_replaced_by", "has_children", "source_release", "url")
    if "records" not in value:
        return selected_fields(value, fields)
    return {**selected_fields(value, ("_provider_page", "url", "source_release")),
            "records": [selected_fields(row, fields) for row in value["records"]]}


TRIAL_FIELDS = (
    "NCTId", "BriefTitle", "OverallStatus", "Phase", "StudyType", "EnrollmentCount",
    "EnrollmentType", "HasResults", "LocationCountry", "Sex", "MinimumAge", "MaximumAge", "StdAge",
    "HealthyVolunteers",
)


def project_trial(row, processed_at):
    from .trial_records import invalid_trial, module

    protocol = module(row, "protocolSection")
    modules = {
        "identificationModule": ("nctId", "nctIdAliases", "briefTitle"),
        "statusModule": ("overallStatus",),
        "designModule": ("studyType", "phases"),
        "eligibilityModule": ("sex", "minimumAge", "maximumAge", "stdAges", "healthyVolunteers"),
    }
    result = {name: {key: data[key] for key in keys if key in data}
              for name, keys in modules.items() if (data := module(protocol, name))}
    if enrollment := module(module(protocol, "designModule"), "enrollmentInfo"):
        result.setdefault("designModule", {})["enrollmentInfo"] = {
            key: enrollment[key] for key in ("count", "type") if key in enrollment
        }
    locations = module(protocol, "contactsLocationsModule").get("locations", [])
    if not isinstance(locations, list) or any(not isinstance(location, dict) for location in locations):
        invalid_trial()
    result["contactsLocationsModule"] = {"locations": [
        {"country": location["country"]} for location in locations if isinstance(location.get("country"), str)
    ]}
    return {"protocolSection": result, "hasResults": row.get("hasResults"),
            "clinical_trials_data_timestamp": processed_at}
