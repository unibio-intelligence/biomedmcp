# Release notes

## 0.3.2

- Update the public Docker runtime to Alpine 3.25 and include upstream CPython maintenance fixes. Verify the exact platform manifest during image publication.
- The PyPI installation remains at 0.3.1.

## 0.3.1

- Report partial, truncated search coverage when a provider indicates more records than it makes accessible. Keep evidence references bounded across continuation pages.
- Prefer an exact Orange Book ingredient match for approval lookups. Report a ChEMBL comparison failure when every compound lookup fails.
- Accept GTEx tissue display names for expression and QTL lookups. Recover omitted mouse transcripts when MyGene returns a single Ensembl annotation.
- Clarify which batch errors reject the request and which are returned for an individual call.
- Update the pinned uv release in the container build.
- Route public drug and disease searches to ChEMBL and MONDO via OLS. Preserve identifier, release and attribution through exact record reads.
- Select public variant and dossier defaults using the requested identifier and the available source scopes. Report omitted default sections as coverage limits.
- Distinguish unregistered source operations from scoped access restrictions and identify an upstream HTTP 503 from Europe PMC. Keep the requested literature filters during outages.
- Add structured trial arm types, selected human target and assay metadata, compound descriptors, human assembly metadata, Atlas tissue comparisons, and UniProt cross-reference reads to the public profile.
- Add validated ChEMBL descriptor and human-target activity searches, assay-matched compound comparisons, NCBI-inferred human-to-model-organism orthology, and human assembly links for exact BioProjects.
- Resolve exact FDA Orange Book trade names and application IDs, separate reference products from generic rows, and provide release-bound pagination for generic searches.
- Normalize copied PubMed IDs, preserve retraction links, and report capacity-limited snapshot recovery without repeating the same result window.

## 0.3.0

- Read retained evidence in bounded windows with `read_evidence`. Follow returned actions to continue search and related-record pages or to retry eligible dossier sections.
- Preserve completed dossier sections when an optional provider times out. Report source failures alongside completed evidence.
- Resolve verified ChEMBL ingredients before querying FDA labels and Orange Book approvals.
- Support human-readable trial phase and status filters and match ClinicalTrials.gov countries against listed study sites. Include canonical links in trial and Reactome records.
- Accept copied article identifiers, show PubMed online and print date evidence, and use a verified OpenAlex fallback for article references when Europe PMC is unavailable.
- Require an explicit assembly for genomic variant coordinates. Discover GWAS ontology traits and distinguish GWAS study accessions from association IDs.
- List registered tools in `get_capabilities` and report the deployed build revision when it is configured.
- Normalize trial country aliases before filtering and cursor binding. Use authoritative provider positions for single-source literature date ordering.
- Add a public research profile with reviewed provider operations, caller-scoped evidence and a pre-dispatch boundary for protected patient input and personal medical requests.
- List all 49 reviewed providers in the public research profile, with bounded data from 46 and optional exact ORCID iD lookup from a verified CC0 snapshot. Show the scope and original-provider link for each source.
- Keep admitted evidence snapshots for ten minutes under application cache pressure with a per-caller admission limit. Preserve dossier results when recovery storage is full and distinguish expiration from early storage loss.
- Report source licenses and known data releases in evidence. Distinguish scoped Reactome pathway data from graphical assets and dated ORCID membership from the live registry.
- Correct identity handling for Cancer Hotspots, EMA, GWAS, GEO and legacy DOIs. Include provider-reported years in federated date ordering and pin the Human Protein Atlas download to the reviewed release.
- Ask for an explicit trait, gene or identifier when a public GWAS search supplies ambiguous text. Warn that a trait name with no exact Catalog match does not establish that the trait has no associations.
- Update the container's SQLite library to 3.55.0, which fixes CVE-2026-119586.

## 0.2.10

Versions 0.2.7 to 0.2.9 were not published; this entry covers all changes since 0.2.6.

- Point WHO permission evidence to the current official copyright notice; source eligibility and use restrictions are unchanged.
- Clarify that anonymous quota snapshots follow the current outbound network; rotating connector networks can show different remaining allowances.
- Allow Europe PMC search up to 45 seconds within the existing provider/request deadlines; other HTTP routes retain their 30-second allowance. Provider timeouts and failures remain explicit.
- Send Europe PMC sorting separately from Boolean predicates and reject provider rows that contradict requested preprint, open-access or date filters.
- Fall back to NCBI PMC after an unconstrained Europe PMC full-text timeout, preserving article identity and explicit source restrictions.
- Accept and preserve Ensembl species-inventory taxonomy IDs reported as canonical decimal strings, while retaining strict validation of release numbers and measurements.
- Resolve unambiguous preferred disease names before dossiers; block obsolete IDs from association and related-record discovery while preserving provider alternatives.
- Compact dossier evidence before the final envelope limit, retain useful field excerpts and provide record follow-ups with complete acquired evidence recovery.
- Reduce gene candidate transcript payloads and rank exact aliases ahead of broad matches without auto-resolving ambiguous identity.
- Clarify conditional gnomAD identity routes, biologic approval coverage and pathway text-match strength.
- Preserve Uvicorn access-log fields during credential redaction so request logging does not raise formatter errors.
- Refresh the GTEx provider contract, preserve current tissue ontology codes, and honor tissue selection for provider median expression.
- Clarify variant evidence sections versus source IDs and which literature filters Europe PMC supports.
- Update the pinned BusyBox packages and retain the reviewed, time-limited SQLite CLI applicability exception.
- Rename the product display name to Ubi BioMed in MCP initialization, sign-in pages and the CLI OAuth client. Package, command and endpoint names are unchanged.
- Return compact `build_dossier` sections. Values repeated in every row of a list move to one `shared` object (`view: "factored_rows"`); rebuild a row by deep-merging `shared` with it. Sections above 9,000 bytes keep a leading window of rows, report the withheld counts and add a `get_record` or `get_variant_evidence` follow-up in `next_actions` that returns the complete section. Withheld rows are not absence.
- Hosted servers no longer serve the bundled synthetic study. They list `analyze_study` only when an installed manifest enables a non-synthetic release; batches and the study source apply the same rule. Local profiles keep the demo.
- `get_capabilities` for `study`, `gtex` and `gnomad` links record schemas under `record_schema_resources` instead of inlining them. New schema resources: `qtl` and `study_derived`.
- Stop advertising sections and sources that the source license policy holds back (OncoKB, MyVariant-backed COSMIC, CGI and conservation, DisGeNET and EPO patents). Schemas and `get_capabilities(entity=...)` list only released sections; held sources remain rejected at execution.
- Remove references to the separate Ubi platform from tool descriptions, server instructions and the guide.
- Point unresolved identities to `resolve_entity`. Report unreleased sources as not available on this service rather than retryable.
- Shorten the per-section source notice; the full license review stays in `get_capabilities(source=...)`.
- Omit unset filters from the query echo.
- Require OpenTelemetry API 1.45.2 and update the runtime OpenSSL packages to 3.5.10-r0.
- Preserve valid study benchmark measurements when optional macOS hardware queries are unavailable.
- List PubMed Central as configured in `get_capabilities`, with its article full-text and asset metadata routes.
- Require `mcp>=2.2.0` and `dnspython>=2.9.2`.
- Remove pip and ensurepip from the runtime container image, and update the test image's git package to 2.52.1.
- Link to the Ubi BioMed overview on the UniBio Intelligence docs site from the
  package metadata and README.

## 0.2.6

- Update the container zlib package to 1.4.

- Require exact BioPortal class identities, valid mapping attribution and consistent
  provider page metadata before returning ontology records.
- Reject malformed ontology inventory rows and mappings unrelated to the requested class.
- Report missing public documentation links as failures on hosts with automated
  access restrictions; observed HTTP 403 refusals and the reviewed FDA
  abuse-detection redirect remain explicitly unverified.
- Report the installed package version during MCP initialization.
- Clarify source evidence limits and installation guidance.

## 0.2.5

- Remove the `build_dossier` workflows `literature_review`,
  `patent_landscape` and `study_summary`; use `search_literature` or
  `search_records` instead.
- Remove the unused `python-Levenshtein`, `thefuzz`, `aiohttp`, `requests` and
  `python-dotenv` dependencies.
- The adapter packages ship only inside the `biomedmcp` wheel, under its
  Apache-2.0 license.
- Reimplement the MyGene, MyChem, MyDisease, Open Targets and BioPortal
  adapters from the public API contracts. Each now exposes only the
  operations the research service and `query_source` use; adapter tool
  descriptions and schemas changed accordingly.

## 0.2.4

- Rename all 13 MCP tools and CLI operations to verb-object names, such as
  `get` to `get_record`, `capabilities` to `get_capabilities`, `batch` to
  `run_batch` and `quota` to `get_quota`. Old names are rejected; update
  client prompts and scripts. Source IDs and `query_source` operations are
  unchanged.
- The adverse-event entity is now `adverse_event`.
- Add tool titles and shorter routing descriptions. `build_dossier` sections
  are listed in its schema, and an unknown section fails validation.
- Follow-up actions returned in results use the new tool names.

## 0.2.3

- Add Python package, container and MCP Registry installation routes.
- Start a local MCP server with `biomedmcp mcp --transport stdio`.
- Use linked LDLR and PCSK9 evidence-notebook examples.
- Limit Python source distributions to build, runtime and license inputs.
- Require patched Authlib and dnspython dependencies.

## 0.2.1

- Install one wheel with all biomedical adapters included.

- Read accessible PMC full text more reliably, including tables, captions and footnotes. Requests can fall back to NCBI PMC when Europe PMC is unavailable.
- Retrieve ClinVar assertions directly from NCBI, with separate germline, clinical-impact and oncogenicity results.
- Search OpenAlex authors and their works, and retrieve article citations and references.
- Read manufacturer-submitted FDA drug-label text and official label links.
- Retrieve AlphaMissense and optional EVE variant scores. Predictor coverage and dataset requirements vary by source.
- Continue public searches and recover public results across requests without signing in, where anonymous access is enabled.
- Improve gene, disease, pathway, pharmacogenomics and Orange Book lookups, local startup reliability and dependency security.
- Remove Semantic Scholar and its TLDR routes. Use PubMed, Europe PMC or OpenAlex for literature discovery.

## 0.2.0

- Introduce `biomedmcp`: biomedical retrieval, literature and trial search, variant evidence and public-study analysis through MCP, Python and the JSON CLI.
- Add local and hosted connection options, search continuation and recoverable results.
