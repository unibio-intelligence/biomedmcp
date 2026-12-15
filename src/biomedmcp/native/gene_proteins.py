"""Qualify a bounded UniProt search against a resolved MyGene identity."""

import re

from .shapes import collection

FIELDS = ["accession", "id", "protein_name", "gene_primary", "organism_name", "organism_id",
          "length", "reviewed", "xref_geneid", "xref_ensembl", "xref_hgnc"]


def stable_references(row):
    for ref in row.get("uniProtKBCrossReferences", []):
        database = ref["database"]
        if database in {"GeneID", "HGNC"}:
            yield database, ref["id"], None
        elif database == "Ensembl":
            for prop in ref.get("properties", []):
                if prop.get("key") == "GeneId" and re.fullmatch(r"ENS[A-Z]*G[0-9]+(?:\.[0-9]+)?", prop["value"]):
                    yield database, prop["value"], ref.get("isoformId")


def qualified_proteins(value, gene):
    from ..public_release import project_protein_identity

    species = gene["species"]
    symbol = gene["symbol"].casefold()
    expected = {
        "GeneID": {gene["entrez_id"]} if gene.get("entrez_id") else set(),
        "HGNC": {gene["hgnc_id"]} if gene.get("hgnc_id") else set(),
        "Ensembl": {identifier.split(".")[0] for identifier in gene.get("ensembl_ids", [])},
    }
    results, candidates = [], []
    seen = set()
    for row in collection(value, ("results",)):
        accession = row["primaryAccession"]
        if row.get("organism", {}).get("taxonId") != species or accession in seen:
            continue
        seen.add(accession)
        names = [entry["geneName"]["value"] for entry in row.get("genes", []) if "geneName" in entry]
        primary_match = symbol in {name.casefold() for name in names}
        refs = list(stable_references(row))
        matched = [(database, identifier, isoform) for database, identifier, isoform in refs
                   if identifier.split(".")[0] in expected[database]]
        conflicts = {database for database, _, _ in refs if expected[database]} - {
            database for database, _, _ in matched
        }
        if not primary_match or not matched or conflicts:
            candidates.append({"primaryAccession": accession, "taxon_id": species, "primary_genes": names,
                               "match_type": "unverified_alias" if names and not primary_match
                               else "unverified_identity"})
            continue
        compact = project_protein_identity(row, species=species)
        supporting_ids = [{"database": database, "id": identifier}
                          for database, identifier in dict.fromkeys((a, b) for a, b, _ in matched)]
        isoforms = sorted({isoform for _, _, isoform in matched if isinstance(isoform, str)
                           and re.fullmatch(re.escape(accession) + r"-[1-9][0-9]*", isoform)})
        results.append({
            **compact, "match_type": "verified_gene_cross_reference", "isoform_accessions": isoforms,
            "identity_evidence": {
                "gene_symbol": gene["symbol"], "entrez_id": gene.get("entrez_id"),
                "protein_accession": accession, "taxon_id": species,
                "source": "uniprot", "gene_identity_source": "mygene",
                "cross_references": supporting_ids,
                "url": f"https://www.uniprot.org/uniprotkb/{accession}/entry",
            },
        })
    results.sort(key=lambda row: not row.get("entryType", "").startswith("UniProtKB reviewed"))
    return {
        "results": results, "unverified_candidates": candidates, "qualified_gene": gene,
        **({"source_release": value["source_release"]} if value.get("source_release") else {}),
        **({"resolution": "ambiguous" if candidates else "empty",
            "match_status": "unresolved"} if not results else {"match_status": "verified"}),
    }
