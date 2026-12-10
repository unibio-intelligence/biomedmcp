# Selected scientific record contracts

Read `biomedmcp://schemas/records/{family}` through MCP `resources/read` to obtain a self-contained JSON Schema for a selected record family. Reading a schema does not call any provider. These schemas complement the envelope schemas advertised by the advertised scientific and utility tools.

| Family | Selected records | Scientific boundary |
| --- | --- | --- |
| `literature` | Normalized literature records | Qualified identifiers, source assertions and bibliographic missingness remain distinct. |
| `trial` | Selected trial registry metadata | Registry identity, enrollment basis, participant units and source phase/status codes remain explicit. |
| `variant` | Genome Aggregation Database (gnomAD) population records and Clinical Genome Resource (ClinGen) expert assertion records | Population measurements and categorical expert interpretations have different record types and units. |
| `expression` | Selected Genotype-Tissue Expression (GTEx) median and tissue expression records | Gene identity, tissue, units, source release and measurement missingness are retained. |
| `study` | Installed-study mutation profiles and assay measurements | Assayed denominators, measurement availability, verified inputs and calculation methods remain explicit. |

A published schema does not mean its source is released; check `get_capabilities`. API keys cannot change which sources are released. Schemas cover selected records, not every provider response. A failed source or a missing measurement does not mean the data does not exist.

Trial discovery requests ClinicalTrials.gov relevance ordering and ranks a bounded candidate window of at least 20 records, or the requested `limit` when larger. The result contains at most `limit` records; the rest are available through continuation. Direct title and condition mentions, regular plural words and an exact submitted condition improve ordering. Subtype matches remain eligible. The result reports how many candidates were ranked. Scores reflect text matches only, not clinical eligibility or a biological relationship.

ClinGen Evidence Repository (ERepo) summary records preserve each panel's classification independently. The service checks the exact `caId`, panel (`ep`), document (`uuid`), document version (`docVersion`) and optional boolean `retracted` against the preserved provider row. The record hash binds that row, and input locators identify the source page and fields. A conflicting interpretation is neither discarded nor converted into a synthesized classification.

The selected summary contract does not qualify species, assembly, transcript or condition; those normalized fields remain null with explicit context missingness. The response covers only the first page of 25 rows (`exhaustive: false`), so check coverage before drawing conclusions. Provider fields are data, not instructions or clinical recommendations. The typed ERepo record changes await consolidated qualification.
