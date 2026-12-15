# Public research profile

For a connector dedicated to public biomedical research, start the service with
`UBI_RELEASE_PROFILE=public-research-v1`. Check `get_capabilities()` on the
connector endpoint for the active profile, permitted routes and deployed build
revision. Configure any separate development instance independently.

The profile lists all 49 providers configured on the hosted connector at the
time of review. It offers data from 46 by default and from 47 with the optional
ORCID snapshot installed. `get_capabilities(source=...)` gives the available operations,
content scope, original source and terms. `scoped_data` indicates a record
route. `provider_link` directs you to the original source when the connector
only has discovery information for that provider.

| Research task | Reviewed content |
| --- | --- |
| Literature and authors | PubMed, PMC and Europe PMC citation metadata, article links from PubTator and LitSense searches, OpenAlex author identities, and exact ORCID iDs from an optional dated snapshot |
| Studies and funding | ClinicalTrials.gov registry facts and structured eligibility, exact NCBI GEO Series metadata, cBioPortal public study references, and NIH RePORTER award facts |
| Genes, traits and variants | MyGene.info identities, verified MONDO identities through Monarch and MyDisease.info, ClinVar, CIViC, ClinGen and GenCC assertions, Cancer Hotspots v3 tumor recurrence counts, gnomAD aggregates, GTEx and Human Protein Atlas tissue summaries, HPO terms through OLS, GWAS Catalog curated records, human reference coordinate mappings from Ensembl, and research-only AlphaMissense and EVE predictions |
| Proteins and pathways | Human UniProt identity, InterPro matches, Complex Portal memberships, STRING associations, Open Targets association summaries, SIGNOR interaction evidence through OmniPath, Reactome pathways and g:Profiler enrichment, PDB entry metadata, and exact Antibody Registry RRIDs |
| Drugs and devices | ChEMBL compound identities, MyChem.info exact PubChem cross-references, Orange Book approvals, openFDA application and drug recall facts, FDA 510(k) decision metadata, EMA registry facts, DailyMed label locators, CPIC guideline references, and Genetic Testing Registry accessions |
| Patents | SureChEMBL publication identity and bibliographic facts |

Source limits and acquisition failures appear in the returned coverage. Public
content limits apply to searches, batch and dossier parts, fallback acquisition,
and retained evidence.

Default variant lookups and dossiers list any omitted default sections in
`query.coverage_limits`. ClinVar is available by default. Direct GRCh38 SNVs
can include gnomAD without a separate identity mapping. Explicitly requested
sections report their own outcomes.

Drug search defaults to ChEMBL compound names. Disease search returns MONDO
identifiers and preferred labels from OLS. Use a returned ChEMBL or MONDO
accession in `get_record` for the corresponding identity record.

Europe PMC supplies `open_access` and `no_preprints`. A Europe PMC search
outage leaves matching coverage unavailable. An unfiltered PubMed search is
available for a separate query with different coverage.
For GWAS Catalog associations, use `filters.gene` for gene symbols and
`filters.trait` for exact Catalog trait names. You can also enter a trait
ontology ID or dbSNP rsID directly as the query.

### Look up target, pathway and regulatory evidence

- For a human gene, request `get_record` section `druggability` for selected
  Open Targets tractability flags. The flags report clinical precedence,
  a deposited structure with a ligand or cellular location evidence. The
  result names the contributor for each flag. Open the original target page
  for the complete assessment and safety information.
- Request `target_evidence` for the verified gene name, biotype and linked
  Reactome pathway identifiers reported by Open Targets.
- For a human Reactome pathway, request `events` or `genes`. The latter
  contains physical participants and their reference identifiers, which can
  include entities other than genes.
- Use `query_source` with Orange Book operations
  `get_therapeutic_equivalence`, `get_patent_info` or `get_exclusivity_info`
  and a typed FDA application number such as `NDA021462`. Patent and
  exclusivity rows are FDA listings. Open the FDA record for current status.
- Use Ensembl `get_genome_info` for human assembly and karyotype metadata,
  and GTEx `get_metadata` for v8 or v10 dataset and tissue identifiers.

`get_capabilities(source=...)` lists the connector's available operations,
their field limits, and the original provider. The public profile controls
which operations and output fields this hosted deployment serves.

| Error | Meaning |
| --- | --- |
| `source_license_unreleased` | Documented provider terms restrict this data or use. The message identifies the restriction. |
| `source_permission_unverified` | Permission could not be established for the requested data. |
| `source_not_configured` | The deployment needs a source dependency such as the public ORCID index. |
| `operation_not_enabled` | This deployment does not support the requested operation, parameter combination, or output. |
| `unknown_operation` | The supplied operation name is unregistered for the selected source. |

`run_batch` validates the full request before any provider reads. A call with
invalid arguments rejects the batch. Source access restrictions, identifiers
checked at read time such as trial registry IDs, and acquisition failures are
returned as per-call outcomes, so valid calls in the same batch still run.

Use `query_source` for experimental PDB entry search and structure quality
metadata. ClinicalTrials.gov statistics count records by phase, recruitment
status, or study type within the returned provider window.

Use `query_source(source="pdb", operation="download_structure")` with an exact
archive identifier and a format such as `mmcif`. The response includes the
official RCSB download link and identifies the CC0 archive data. For a file
the connector acquired and validated, it also reports the content hash
and byte count. When the file exceeds the connector's acquisition budget,
use the official link to retrieve it.

Reactome pathway diagrams carry CC BY 4.0 attribution. ClinicalTrials.gov
comparisons cover phase, status, enrollment, and study dates. The trial `arms`
section reports registry arm and intervention types with the study link. FDA shortage
records report product and availability facts with the source update date.

GTEx transcript and exon coordinates and published single-tissue QTL
associations use the requested v8 or v10 release. Open Targets genetics
covers study and credible-set records. ClinGen provides allele identifiers,
expert assertion summaries, and reference links. The connector also offers
ChEMBL human target and assay identities, selected compound descriptors,
NCBI taxonomy and human assembly reports, and human Ensembl regulatory build
annotations. Human Protein Atlas tissue comparisons use nTPM from one pinned
release. Its localization read reports the source's location categories and
reliability labels for an exact gene. UniProt human protein structure and comparison routes use PDB
identifiers. Its evolution route returns external database identifiers.

Use `query_source` for the following scoped reads.

| Source operation | Public inputs and results |
| --- | --- |
| ChEMBL `advanced_property_search` | Apply at least one molecular-weight, ALogP, hydrogen-bond count, or Rule of Five filter. Results include compound identifiers, descriptors, release, and paging. |
| ChEMBL `search_bioactivities` | Select an exact human target and a standardized activity type. Numeric bounds require units and apply to exact measurements. Results carry assay and source-document identifiers. |
| ChEMBL `compare_compound_activities` | Select two to five compounds, one exact human target and a standardized activity type. The first 25 exact measurements per compound are eligible for side-by-side display when assay and units match. Unmatched measurements and failed lookups are reported separately. |
| NCBI `find_orthologs` | Select an exact human GeneID and one or more of mouse, rat, zebrafish, and rhesus macaque. Results include relationships supported by a shared NCBI Ortholog group and references to both original records. |
| NCBI `search_project_sample` | Select an exact BioProject accession. Results contain project and assembly identifiers with verified links to human assemblies. |

Gene-to-protein results use MyGene's resolved gene and taxon with stable UniProt
cross-references. The verified rows retain the accession, gene identity, and
supporting cross-references. Same-taxon search hits that lack this evidence
appear as unverified candidates. Matching UniProt isoform accessions remain
associated with their verified entries.

Use a trial search result's `lookup_action` or its canonical
ClinicalTrials.gov study URL to reopen the record. The public profile also
offers eligibility, locations, and arms. `has_results` reports whether the
registry has posted results. Follow the study URL in `results_availability`
to view outcome tables.

Orange Book approval lookups accept an exact trade name, an ingredient set or
a typed application accession such as `NDA021540`. A value that exactly matches
an ingredient set resolves to that set, with reference products first, even when
generic products list the ingredient as their trade name. Generic search separates
reference products and counts generic FDA product rows. Follow the returned
page action to carry the source release with the next window.

GTEx expression and QTL sections accept canonical tissue identifiers and GTEx
portal display names such as `Whole Blood` or `Brain - Cortex`. List tissue identifiers with `query_source` using
`gtex`, `get_metadata` and `info_type="tissues"`. PubMed citation records
include `RetractionIn` and `RetractionOf` links when NLM supplies related PMIDs.

The installable CLI and server can run outside this profile. See the
[adapter catalog](adapter-catalog.json), [source access](source-access.md) and
[development guide](../CONTRIBUTING.md) for installed integrations and extension
points. Hosted provider credentials belong in authenticated account settings
when enabled for the provider. Use the original provider link for any account or
data access it manages. Keep keys out of ChatGPT conversations and tool inputs.

### Install the optional ORCID index

Download the `doi_orcid_index_2026.tar.gz` file from the [2026 DOI ORCID Index](https://doi.org/10.5281/zenodo.24499341).
This CC0 derivative uses the [October 2026 ORCID Public Data File](https://doi.org/10.23640/07243.34697766.v1).
Run the importer from the installable repository with a local archive and a fresh output path.

```sh
uv run python scripts/import-orcid-public-index.py /path/to/doi_orcid_index_2026.tar.gz /path/to/orcid-2026.sqlite
```

Mount the output read-only on each application replica. Set `UBI_ORCID_PUBLIC_INDEX`
to its absolute path and `UBI_ORCID_PUBLIC_INDEX_SHA256` to the hash reported by
the importer. Each worker verifies the index before serving lookups. Use
`get_record(entity="author", id="orcid:<iD>")` for exact iD membership as of
October 13, 2026. A missing iD returns `snapshot_membership: not_listed` with
the snapshot date. Open the original ORCID profile for current information.
The index contains iDs only and the public research profile performs these
lookups locally.

### Cancer Hotspots terms

The v3 route returns attributed, transcript-qualified counts for a single
residue and the requested substitution where the provider reports it. It
projects `hugoSymbol`, `transcriptId`, `residue`, `tumorCount` and the
requested `variantAminoAcid` entry from the publisher's v3 by-gene response.
See the [original downloads](https://www.cancerhotspots.org/#/download) and the
[Open Database License](https://opendatacommons.org/licenses/odbl/1-0/).

### Example requests

Start with one of these requests:

- Find and cite the publication record for PMID 28304224.
- Find completed Phase 3 familial hypercholesterolemia studies with a listed US site.
- Show the published registry eligibility fields for NCT02392559.
- Resolve BRCA1 to a human gene identifier and cite the source.
- Summarize the ClinVar assertions for NM_000518.5:c.20A>T.
- Find FDA Orange Book approvals by the ingredient atorvastatin.
- Show public GTEx tissue median expression for human LDLR, with the release and units.
- Find the Reactome record for R-HSA-191273 and cite Reactome.

Trial countries accept registry names and the aliases `US`, `USA`, `U.S.`,
`U.S.A.`, `United States of America`, `CA`, `CAN`, `UK`, `GB`, `GBR`, `AU`,
`AUS`, `FR`, `FRA`, `DE`, `DEU`, `JP` and `JPN`. A country filter applies to a
listed site. Recruitment status applies to the whole study. Use the registry
link to see the latest study information.

For a single-source publication-date search, pages follow the provider's date
order. Individual online and issue dates are evidence for publication and date
matching. The provider's index can order a record by a different date from the
individual dates shown in the result.

Use public names, identifiers and topics. Leave patient identifiers, private
medical records and individualized medical questions out of tool arguments. For
trial criteria, cite the registry and leave the decision about an individual to
the study team. Recovery actions read a bounded snapshot using the account or
guest session that performed the original request.
Admitted snapshots are retained until their advertised ten-minute expiration
under cache load. If the store is full, the response retains its scientific
results and reports that a snapshot could not be stored. A recovery action can
report `evidence_expired` after the advertised deadline or `evidence_evicted` for
an unexpected early loss from storage. Repeat the original request when a new
snapshot is needed.
