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

Drug and variant dossiers list out-of-scope default sections and related studies
or articles in `query.coverage_limits`. Use the corresponding search tool for
related study or article discovery.
For GWAS Catalog associations, use `filters.gene` for gene symbols and
`filters.trait` for exact Catalog trait names. You can also enter a trait
ontology ID or dbSNP rsID directly as the query.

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
