"""Native scientific acquisition. Retained Ubi clients are reused in-process.

External provider selectors are closed enums in the catalog. URLs never come
from tool arguments. A missing annotation is not synthesized from a name match.
"""

import asyncio
import os
import re
from datetime import datetime

from ..errors import ResearchError
from ..pagination import numeric_total, page_payload
from ..public_release import active as public_release_active
from ..public_release import gated, project_fda_facts, project_trial, selected_fields
from ..trial_records import has_trial_country, trial_record
from . import complexportal, gwas, interpro, monarch, ols
from .http import ProviderHTTP, segment
from .identity import gene_matches, qualify_gene
from .literature import PUBTATOR, Literature, article_id
from .shapes import collection, invalid_shape
from .string import ADDED_NODES, network
from .variants import Variants

CHEMBL_ID = re.compile(r"CHEMBL[1-9]\d*", re.IGNORECASE)
GTR_ID = re.compile(r"GTR([0-9]{9})", re.IGNORECASE)
DRUG_INGREDIENT_SECTIONS = frozenset({"label", "regulatory", "safety", "shortage", "approvals"})


def identifier(value, pattern, message):
    if not re.fullmatch(pattern, value):
        raise ResearchError("invalid_identifier", message)
    return value


async def once(context, key, call):
    if key not in context:
        context[key] = asyncio.create_task(call())
    return await asyncio.shield(context[key])


class NativeProviders:
    def __init__(self, adapters, http=None):
        self.adapters = adapters
        self.http = http or ProviderHTTP()
        self.literature = Literature(self.http)
        from .openalex import OpenAlex

        self.openalex = OpenAlex(self.http)
        self.variants = Variants(self.http)
        from .regulatory import Regulatory

        self.regulatory = Regulatory(self.http)

    async def adapter(self, source, operation, **params):
        public = public_release_active()
        if source == "mygene" and public and operation == "query_genes" and (fields := params.get("fields")):
            params["fields"] = ",".join(field for field in fields.split(",") if field not in {"go", "uniprot"})
        if source == "gtex" and public and operation == "query_expression" and (
            params.get("query_type") != "gene_median" or params.get("dataset_id") not in {"gtex_v8", "gtex_v10"}
        ):
            raise gated(source)
        if source == "uniprot" and public and operation == "query_proteins":
            params.update(fields=["accession", "id", "protein_name", "gene_names", "organism_name",
                                  "organism_id", "length", "reviewed"], include_features=False)
            if params.get("query_type") == "advanced":
                params["query"] = f"({params['query']}) AND organism_id:9606"
            value = await self.adapters.call(source, operation, params)
            rows = value.get("results", [value])
            if any(row.get("organism", {}).get("taxonId") != 9606 for row in rows):
                raise gated()
            return value
        if source != "clinical-trials" or not public:
            return await self.adapters.call(source, operation, params)
        processed_at = await self.trial_data_timestamp()
        value = await self.adapters.call(source, operation, params)
        if await self.trial_data_timestamp() != processed_at:
            raise ResearchError("source_version_changed", "The trial registry changed during acquisition. Retry the same query.", retryable=True)
        if operation in {"get_trial_statistics", "compare_trials"}:
            return {**value, "source_release": processed_at}
        if operation == "search_studies":
            return {**{key: value[key] for key in ("nextPageToken", "totalCount") if key in value},
                    "studies": [project_trial(row, processed_at) for row in collection(value, ("studies",))],
                    "source_release": processed_at}
        return project_trial(value, processed_at)

    async def trial_data_timestamp(self):
        version = await self.http.get("https://clinicaltrials.gov/api/v2/version")
        processed_at = version.get("dataTimestamp") if isinstance(version, dict) else None
        try:
            if not isinstance(processed_at, str) or "T" not in processed_at:
                invalid_shape()
            datetime.fromisoformat(processed_at)
        except ValueError:
            invalid_shape()
        return processed_at

    async def trial_arms(self, value):
        from clinical_trials_mcp.contracts import CONTRACT

        from ..trial_records import module

        identity = identifier(value, r"NCT\d{8}", "Use a ClinicalTrials.gov NCT identifier.")
        timestamp = await self.trial_data_timestamp()
        url = f"https://clinicaltrials.gov/api/v2/studies/{identity}"
        payload = await self.http.get(url, params={"fields": "NCTId,ArmGroupType,InterventionType"})
        if not isinstance(payload, dict):
            invalid_shape()
        protocol = module(payload, "protocolSection")
        if module(protocol, "identificationModule").get("nctId") != identity:
            invalid_shape()
        arms = module(protocol, "armsInterventionsModule")
        if not arms:
            raise ResearchError("source_unavailable", "The registry did not supply the arm and intervention module.")

        def types(key, enum):
            rows = arms.get(key)
            if rows is None:
                return None
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                invalid_shape()
            allowed = CONTRACT["components"]["schemas"][enum]["enum"]
            result = [row.get("type") for row in rows]
            if any(value is not None and value not in allowed for value in result):
                invalid_shape()
            return result

        result = {
            "nct_id": identity, "source_release": timestamp,
            "url": f"https://clinicaltrials.gov/study/{identity}",
            "arm_types": types("armGroups", "ArmGroupType"),
            "intervention_types": types("interventions", "InterventionType"),
        }
        if await self.trial_data_timestamp() != timestamp:
            raise ResearchError("source_version_changed", "The trial registry changed during acquisition.", retryable=True)
        return result

    async def drug_ingredient(self, value):
        async def molecule(accession):
            result = await self.adapter(
                "chembl", "get_compound_details", chembl_id=accession,
                include_structure=False, include_properties=False,
            )
            if not isinstance(result, dict) or result.get("molecule_chembl_id") != accession:
                raise ResearchError("invalid_source_response", "ChEMBL did not confirm the requested molecule.")
            return result

        accession = value.upper()
        record = await molecule(accession)
        hierarchy = record.get("molecule_hierarchy") or {}
        if not isinstance(hierarchy, dict):
            invalid_shape()
        parent = hierarchy.get("parent_chembl_id") or accession
        if not isinstance(parent, str) or not CHEMBL_ID.fullmatch(parent):
            invalid_shape()
        ingredient = record if parent == accession else await molecule(parent)
        name = ingredient.get("pref_name")
        if not isinstance(name, str) or not name.strip() or not re.fullmatch(r"[\w\s,()'./+\-]{1,120}", name):
            raise ResearchError(
                "unresolved_identity", "ChEMBL did not supply a usable preferred ingredient name.",
                correction="Use a verified active ingredient name for the requested sections.",
            )
        return {
            "input_chembl_id": accession,
            "ingredient_chembl_id": parent,
            "ingredient_name": name.strip(),
            "match_scope": "preferred_name" if parent == accession else "parent_active_moiety",
            "url": f"https://www.ebi.ac.uk/chembl/explore/compound/{accession}",
        }

    async def gene(self, value, species=9606):
        query = await self.adapter(
            "mygene",
            "query_genes",
            query=value,
            fields="symbol,name,taxid,entrezgene,ensembl,HGNC,alias,uniprot,go",
            species=str(species),
            limit=25,
        )
        rows = collection(query, ("hits",))
        exact = [r for r in rows if gene_matches(r, value, species)]
        if len(exact) != 1:
            if len(exact) > 1:
                raise ResearchError(
                    "ambiguous_identifier",
                    "Multiple exact gene records; choose a species-qualified stable identifier.",
                )
            raise ResearchError(
                "unresolved_identity",
                "No exact gene identity for this ID; call resolve_entity to inspect candidates before joining sources.",
            )
        row = exact[0]
        identity = qualify_gene(row, species)
        ensembl = identity["ensembl_ids"]
        return {
            **row,
            "qualified_identity": identity,
            "ensembl_id": ensembl[0] if len(ensembl) == 1 else None,
            "url": f"https://mygene.info/v3/gene/{row.get('_id')}",
        }

    async def search(self, entity, source, query, filters, limit, offset, *, continuation=None):
        if entity == "gene":
            return await self.adapter(
                "mygene",
                "query_genes",
                query=query,
                fields="symbol,name,taxid,entrezgene,ensembl,alias",
                species=str(filters.get("species", 9606)),
                limit=limit,
                from_=offset,
            )
        if entity == "variant":
            return await self.variants.search(query, filters, limit, offset)
        if entity == "article":
            return await self.literature.search_source(
                source, query, filters, limit, offset, continuation=continuation, include_page=True
            )
        if entity == "protein":
            clauses = [f"({query})", f"organism_id:{filters.get('species', 9606)}"]
            if filters.get("reviewed") is not None:
                clauses.append("reviewed:" + str(filters["reviewed"]).lower())
            if filters.get("existence"):
                clauses.append(f"existence:{filters['existence']}")
            clauses += [f'cc_disease:"{x.replace(chr(34), "")}"' for x in filters.get("disease", [])]
            # Retained client now owns exact offset-aware HTTP pagination too.
            return await self.adapter(
                "uniprot",
                "query_proteins",
                query=" AND ".join(clauses),
                query_type="advanced",
                limit=limit,
                offset=offset,
                **({"page_cursor": continuation} if continuation else {}),
            )
        if entity == "drug" and source == "ema":
            return await self.regulatory.ema(query, limit=limit, offset=offset)
        if entity == "drug" and source == "who":
            return await self.regulatory.who(
                query,
                product_type=filters.get("product_type") or "finished_pharma",
                limit=limit,
                offset=offset,
            )
        if entity == "drug" and source == "chembl":
            result = await self.adapter("chembl", "search_compounds", query=query, limit=limit, offset=offset)
            rows = collection(result, ("molecules",))
            return {
                "records": [{**row, "id": row["molecule_chembl_id"]} for row in rows],
                "source_release": result["source_release"], "total": result["total"],
            }
        if entity == "drug":
            return await self.adapter("mychem", "search_chemical", q=query, size=limit, from_=offset)
        if entity == "disease" and source == "ols":
            return await ols.mondo_search(self.http, query, limit, offset)
        if entity == "disease":
            return await self.adapter("mydisease", "search_disease", q=query, size=limit, from_=offset)
        if entity == "phenotype":
            return await ols.search(self.http, query, limit, offset)
        if entity == "trial":
            if source == "nci":
                key = os.getenv("NCI_API_KEY")
                if not key:
                    raise ResearchError("source_unavailable", "NCI trials require a configured NCI_API_KEY.")
                params = {"keyword": query, "size": limit, "from": offset}
                if filters.get("gene"):
                    params["biomarkers.name"] = filters["gene"]
                if filters.get("phase"):
                    params["phase.phase"] = filters["phase"]
                if filters.get("status"):
                    params["current_trial_status"] = filters["status"]
                if filters.get("disease"):
                    params["diseases.name"] = filters["disease"]
                if filters.get("drug"):
                    params["interventions.name"] = filters["drug"]
                data = await self.http.get(
                    "https://clinicaltrialsapi.cancer.gov/api/v2/trials",
                    params=params,
                    headers={"x-api-key": key},
                )
                rows = [trial_record(row, source) for row in collection(data, ("data",))]
                total = numeric_total(data.get("total"))
                exhausted = offset + len(rows) >= total if total is not None else len(rows) < limit
                return page_payload(
                    rows,
                    raw_count=len(rows),
                    total=total,
                    exhausted=exhausted,
                    next_offset=None if exhausted else offset + len(rows),
                    exhaustion_basis="total" if total is not None else "short_window",
                )
            args = {
                "query": " ".join([query, filters.get("gene", "")]).strip(),
                "page_size": limit,
                "count_total": True,
            }
            if filters.get("disease"):
                args["condition"] = " OR ".join(filters["disease"])
            if filters.get("drug"):
                args["intervention"] = " OR ".join(filters["drug"])
            country = filters.get("country")
            if country:
                args["location"] = country
            for key in ["phase", "status"]:
                if filters.get(key):
                    args[key] = filters[key]
            if continuation:
                args["page_token"] = continuation
            elif offset:
                raise ResearchError(
                    "unsupported_cursor", "ClinicalTrials.gov requires its returned page token."
                )
            value = await self.adapter("clinical-trials", "search_studies", **args)
            studies = collection(value, ("studies",))
            rows = [
                trial_record(row, "clinical-trials") for row in studies
                if not country or has_trial_country(row, country)
            ]
            token = value.get("nextPageToken")
            payload = page_payload(
                rows,
                raw_count=len(studies),
                filtered_count=len(studies) - len(rows),
                filtering={"no_matching_country_in_listed_locations": len(studies) - len(rows)} if country else {},
                exhausted=token is None,
                continuation=token,
                total=numeric_total(value.get("totalCount")),
            )
            payload["url"] = "https://clinicaltrials.gov/search"
            if public_release_active():
                payload["source_release"] = value["source_release"]
            return payload
        if entity == "pathway":
            result = await self.adapter(
                "reactome", "search_pathways", query=query, limit=limit, offset=offset
            )
            payload = page_payload(
                result["records"],
                raw_count=result["raw_count"],
                total=result["total"],
                exhausted=result["exhausted"],
                next_offset=None if result["exhausted"] else offset + result["raw_count"],
                exhaustion_basis="total",
            )
            payload["source_input"] = {
                "endpoint": result["search_endpoint"],
                "search_index": result["search_index"],
                "offset": offset,
                "limit": limit,
                "species": result["species"],
                "type": "Pathway",
                "filters_forced": True,
                "source_response_sha256": result["source_response_sha256"],
            }
            payload["warnings"] = result["warnings"]
            return payload
        if entity == "patent":
            return await self.adapter(
                "surechembl", "query_patents", query=query, limit=limit, page=offset // limit + 1
            )
        if entity == "study":
            from ..study_metadata import study_metadata_record

            return {
                "studies": [
                    study_metadata_record(r)
                    for r in self.adapters.extensions.studies().values()
                    if query.casefold() in str(r).casefold()
                ]
            }
        if entity == "pgx":
            return await self.pgx(query, "interactions", filters, limit, offset, discovery=True)
        if entity == "gwas":
            if source == "ols":
                return await ols.gwas_traits(self.http, query, limit, offset)
            return await self.gwas(query, filters, limit, offset, include_page=True)
        if entity == "author":
            if source == "openalex":
                return await self.openalex.search_authors(query, limit, offset)
            raise ResearchError("unsupported_source", "Author discovery uses OpenAlex.")
        if entity == "diagnostic":
            if source == "who-ivd":
                return await self.regulatory.who(
                    query,
                    product_type="ivd",
                    limit=limit,
                    offset=offset,
                    manufacturer=filters.get("manufacturer"),
                )
            if source == "fda-devices":
                return await self.fda(
                    "device/510k",
                    f'device_name:"{query}"',
                    limit,
                    offset,
                    manufacturer=filters.get("manufacturer"),
                )
            if public_release_active():
                return await self.public_gtr(query, limit=limit, offset=offset)
            return await self.ncbi_summary("gtr", query, limit, offset)
        if entity == "adverse_event":
            return await self.fda("drug/event", f'patient.drug.medicinalproduct:"{query}"', limit, offset)
        raise ResearchError("unsupported_search", "Inspect get_capabilities for supported entity searches.")

    async def ncbi_summary(self, database, query, limit=10, offset=0):
        result = await self.literature.eutils(
            "esearch", {"db": database, "term": query, "retmode": "json", "retmax": limit, "retstart": offset}
        )
        ids = collection(result, ("esearchresult", "idlist"), element=str)
        if not ids:
            return []
        data = await self.literature.eutils(
            "esummary", {"db": database, "id": ",".join(ids), "retmode": "json"}
        )
        uids = collection(data, ("result", "uids"), element=str)
        if not set(ids).issubset(uids):
            invalid_shape()
        rows = [data["result"].get(uid) for uid in uids]
        if any(not isinstance(row, dict) or not row or row.get("error") for row in rows):
            invalid_shape()
        return rows

    async def public_gtr(self, query, *, exact=False, limit=10, offset=0):
        if exact:
            match = GTR_ID.fullmatch(query)
            if not match or not int(match[1]):
                raise ResearchError("invalid_identifier", "Use a nine-digit GTR accession without a version suffix.")
            ids = [str(int(match[1]))]
            total = 1
        else:
            found = await self.literature.eutils("esearch", {
                "db": "gtr", "term": query, "retmode": "json", "retmax": limit, "retstart": offset,
            })
            ids = collection(found, ("esearchresult", "idlist"), element=str)
            total = numeric_total(found["esearchresult"].get("count"))
            if total is None or len(ids) != min(limit, max(0, total - offset)):
                invalid_shape()
        if len(set(ids)) != len(ids) or any(not re.fullmatch(r"[1-9][0-9]{0,8}", uid) for uid in ids):
            invalid_shape()
        records = []
        if ids:
            data = await self.literature.eutils(
                "esummary", {"db": "gtr", "id": ",".join(ids), "retmode": "json"}
            )
            returned = collection(data, ("result", "uids"), element=str)
            if len(returned) != len(ids) or set(returned) != set(ids):
                invalid_shape()
            for uid in ids:
                row = data["result"].get(uid)
                accession = f"GTR{int(uid):09d}"
                if (
                    not isinstance(row, dict) or row.get("uid") != uid or row.get("accession") != accession
                    or not isinstance(row.get("testname"), str) or not row["testname"].strip()
                    or not isinstance(row.get("testtype"), str) or row.get("error")
                ):
                    invalid_shape()
                records.append({
                    "id": accession, "name": row["testname"], "test_type": row["testtype"],
                    "url": f"https://www.ncbi.nlm.nih.gov/gtr/tests/{accession}/",
                })
        end = offset + len(ids)
        return {
            **page_payload(
                records, raw_count=len(ids), total=total, exhausted=end >= total,
                next_offset=end if end < total else None, exhaustion_basis="total",
            ),
            "source": "gtr",
            "url": records[0]["url"] if exact else "https://www.ncbi.nlm.nih.gov/gtr/",
        }

    async def fda(self, path, query, limit=10, offset=0, manufacturer=None):
        if manufacturer:
            query += f' AND applicant:"{manufacturer.replace(chr(34), "")}"'
        from openfda_mcp.server import fda_api_request

        value = await fda_api_request(path, search=query, limit=limit, skip=offset)
        rows = collection(value, ("results",))
        if path == "drug/shortages" and public_release_active():
            meta = value.get("meta", {})
            return {
                "records": project_fda_facts(path, rows),
                "source_release": meta.get("last_updated") if isinstance(meta, dict) else None,
                "url": "https://open.fda.gov/apis/drug/drugshortages/",
                "coverage": {"scope": "One FDA source window of reported shortage and availability facts."},
            }
        return project_fda_facts(path, rows) if public_release_active() else rows

    async def pgx(self, focus, section, filters=None, limit=10, offset=0, *, discovery=False):
        public = public_release_active()
        if public and section != "guidelines":
            raise gated("cpic")
        filters = filters or {}
        gene = filters.get("gene")
        drugs = filters.get("drug", [])
        untyped = discovery and not gene and not drugs
        if not gene and not drugs and not untyped:
            gene = focus
        if gene:
            identifier(gene, r"[A-Za-z0-9_.-]{1,40}", "Use a gene symbol for CPIC.")
        field = "genesymbol"
        value = (
            f"eq.{gene.upper()}"
            if gene
            else f"ilike.*{drugs[0].replace('*', '').replace('%', '')}*"
            if drugs
            else None
        )
        if drugs:
            field = "drugname"
        table = {
            "interactions": "pair_view",
            "recommendations": "recommendation_view",
            "frequencies": "population_frequency_view",
            "guidelines": "guideline_summary_view",
            "annotations": "pair_view",
        }[section]
        if section == "recommendations" and gene:
            field = f"lookupkey->>{gene.upper()}"
            value = "not.is.null"
        if section == "guidelines" and gene:
            field = "genes"
            value = f'cs.[{{"symbol":"{gene.upper()}"}}]'
        if section == "frequencies" and drugs:
            raise ResearchError("unsupported_filter", "Population frequencies require a gene, not a drug.")
        params = {field: value, "select": "*", "limit": limit, "offset": offset}
        if untyped:
            # PostgREST quoted literals keep punctuation inside the user's term
            # from becoming OR grammar. Do not guess that a drug name is a gene.
            term = focus.replace("*", "").replace("%", "").strip()
            if not term or any(ord(c) < 32 for c in term):
                raise ResearchError("invalid_parameters", "Use a nonempty CPIC gene or drug search term.")

            def quoted(text):
                return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

            params.pop(field)
            params["or"] = f"(genesymbol.eq.{quoted(term.upper())},drugname.ilike.{quoted('*' + term + '*')})"
        if discovery:
            params["order"] = "pairid.asc"
        if gene and drugs and section in {"interactions", "annotations"}:
            params["genesymbol"] = "eq." + gene.upper()
            params["drugname"] = "ilike.*" + drugs[0].replace("*", "").replace("%", "") + "*"
        if filters.get("cpic_level"):
            params["cpiclevel"] = "eq." + filters["cpic_level"]
        if public:
            params["select"] = "guideline_name,guideline_url,genes"
            params["order"] = "guideline_url.asc"
        rows = collection(await self.http.get("https://api.cpicpgx.org/v1/" + table, params=params), ())
        if not public:
            return rows
        records = []
        for row in rows:
            name, url, entries = row.get("guideline_name"), row.get("guideline_url"), row.get("genes")
            if (
                not isinstance(name, str) or not name.strip()
                or not isinstance(url, str) or not re.fullmatch(r"https://www\.clinpgx\.org/guideline/PA[0-9]+", url)
                or not isinstance(entries, list) or any(
                    not isinstance(entry, dict) or not isinstance(entry.get("symbol"), str) for entry in entries
                )
            ):
                invalid_shape()
            symbols = sorted({entry["symbol"] for entry in entries})
            if gene and gene.upper() not in {symbol.upper() for symbol in symbols}:
                invalid_shape()
            records.append({"name": name, "url": url, "genes": symbols})
        return {"records": records, "source": "cpic", "url": "https://www.clinpgx.org/page/cpicGuidelines"}

    async def gwas(self, focus, filters=None, limit=10, offset=0, *, include_page=False):
        filters = filters or {}
        params = gwas.query(focus, filters, limit, offset)
        data = await self.http.get(gwas.BASE, params=params)
        payload = gwas.window(data, params, filters.get("p_value"))
        return payload if include_page else payload["records"]

    @staticmethod
    def disease_identity(value, payload):
        row = payload.get("disease", payload) if isinstance(payload, dict) else None
        if not isinstance(row, dict) or row.get("_id") != value:
            raise ResearchError(
                "unresolved_identity", "Disease text discovery requires an exact disease record."
            )
        namespace = value.split(":", 1)[0]
        annotation, identity_field, label_field = {
            "MONDO": ("mondo", "mondo", "label"),
            "DOID": ("disease_ontology", "doid", "name"),
        }.get(namespace, (None, None, None))
        selected = row.get(annotation) if annotation else None
        if selected is not None:
            if not isinstance(selected, dict) or selected.get(identity_field) != value:
                raise ResearchError(
                    "unresolved_identity", "Disease annotation does not match the requested identity."
                )
            label = selected.get(label_field)
        else:
            label = row.get("name")
        if (
            not isinstance(label, str)
            or not label.strip()
            or len(label) > 512
            or any(ord(c) < 32 for c in label)
        ):
            raise ResearchError(
                "unresolved_identity",
                "The exact disease record has no qualified preferred label for text discovery.",
            )
        from .disease_identity import alternatives, obsolete

        return {"id": value, "label": label, "source": "mydisease",
                **({"obsolete": True, "consider": alternatives(row)} if obsolete(row) else {})}

    async def record(self, entity, value, *, source=None, species=9606, assembly=None, context=None):
        context = context if context is not None else {}
        if entity == "gene":
            return await once(context, ("gene", value, species), lambda: self.gene(value, species))
        if entity == "variant":
            return await once(
                context, ("variant", value, assembly), lambda: self.variants.resolve(value, assembly)
            )
        if entity == "article":
            return await self.literature.get(value, source)
        if entity == "protein":
            identifier(
                value,
                r"(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-\d+)?",
                "Use a UniProt accession; resolve names first.",
            )
            return await once(
                context,
                ("protein", value),
                lambda: self.adapter(
                    "uniprot",
                    "query_proteins",
                    query=value,
                    query_type="accession",
                    include_sequence=True,
                    include_features=True,
                    fields=[
                        "accession",
                        "id",
                        "protein_name",
                        "gene_names",
                        "organism_name",
                        "length",
                        "reviewed",
                        "xref_pdb",
                        "xref_alphafolddb",
                        "xref_refseq",
                    ],
                ),
            )
        if entity == "trial":
            from ..trial_records import trial_identifier

            value = trial_identifier(value)
            result = await once(
                context,
                ("trial", value),
                lambda: self.adapter(
                    "clinical-trials",
                    "get_study_details",
                    nct_id=value,
                    include_full_protocol=True,
                    include_results=not public_release_active(),
                ),
            )
            record = trial_record(result, "clinical-trials")
            if {"namespace": "nct", "value": value} not in record["identities"]:
                invalid_shape()
            return record
        if entity == "drug" and source == "ema":
            return await self.regulatory.ema(value)
        if entity == "drug" and source == "who":
            return await self.regulatory.who(value)
        if entity == "drug" and source == "chembl":
            identity = identifier(value, CHEMBL_ID, "Use an exact ChEMBL compound accession.").upper()
            row = await self.adapter("chembl", "get_compound_details", chembl_id=identity)
            return {**row, "id": identity}
        if entity == "drug" and source == "orange-book":
            return await once(context, ("orange-book-approval", value), lambda: self.adapter(
                "orange-book", "search_products", approval_identifier=value, limit=25,
            ))
        if entity == "drug":
            return await once(
                context,
                ("drug", value),
                lambda: self.adapter("mychem", "get_chemical_by_id", chemical_id=value, dotfield=False),
            )
        if entity == "disease" and source == "ols":
            identity = identifier(value, r"MONDO:\d{7}", "Use an exact MONDO disease accession.")
            return await ols.mondo_record(self.http, identity)
        if entity == "disease":
            return await once(
                context,
                ("disease", value),
                lambda: self.adapter("mydisease", "get_disease_by_id", disease_id=value, dotfield=False),
            )
        if entity == "pathway":
            identifier(value, r"R-[A-Z]{3}-\d+", "Use a Reactome stable pathway ID.")
            if public_release_active() and not value.startswith("R-HSA-"):
                raise gated()
            result = await self.adapter("reactome", "get_pathway_info", pathway_id=value, detail_level="basic")
            if isinstance(result, dict) and (result.get("basic") or {}).get("stId") == value:
                result["url"] = f"https://reactome.org/content/detail/{value}"
            return result
        if entity == "pgx":
            return await self.pgx(value, "interactions")
        if entity == "gwas":
            if gwas.STUDY_ID.fullmatch(value):
                accession = value.upper()
                return gwas.study(await self.http.get(gwas.STUDIES + "/" + segment(accession)), accession)
            identity = identifier(value, r"[1-9]\d*", "Use a GWAS study accession (GCST…) or a positive association ID.")
            data = await self.http.get(gwas.BASE + "/" + segment(identity))
            result = gwas.record(data, requested_id=identity)
            if result["p_value_status"] == "conflicting_representations":
                result["section_outcomes"] = {"p_value_interpretation": {"outcome": "partial"}}
                result["warnings"] = [
                    "Conflicting p-value representations are preserved without selecting one."
                ]
            return result
        if entity == "phenotype":
            return await ols.record(self.http, identifier(value, r"HP:\d{7}", "Use an HPO term identifier."))
        if entity == "diagnostic":
            if public_release_active():
                return await self.public_gtr(value, exact=True)
            return await self.ncbi_summary(
                "gtr", identifier(value, r"(?:GTR)?\d+(?:\.\d+)?", "Use a GTR test accession.")
            )
        if entity == "adverse_event":
            return await self.fda(
                "drug/event",
                f'safetyreportid:"{identifier(value, r"[0-9]+", "Use a FAERS safety report ID.")}"',
                1,
            )
        if entity == "author":
            if source == "openalex":
                return await self.openalex.get_author(value)
            if value.startswith("orcid:"):
                return await self.adapters.extensions.call("orcid", "get", {"orcid": value[6:]})
            raise ResearchError("invalid_identifier", "Use openalex:A… or orcid:<ORCID> for an author.")
        if entity == "patent":
            return await self.adapters.extensions.call(
                "patents", "get", {"publication": value, "section": "biblio"}
            )
        if entity == "study":
            from ..study_metadata import study_metadata_record

            study = self.adapters.extensions.studies().get(value)
            if not study:
                raise ResearchError("study_unavailable", "Study is not an installed verified release.")
            return study_metadata_record(study)
        raise ResearchError("unsupported_get", "Inspect get_capabilities for supported entity reads.")

    async def section(self, entity, value, name, request, context, source=None):
        params = request.section_parameters.get(name, {})
        if name == "civic" and entity in {"drug", "disease"}:
            from .civic import named_identity

            record = await self.record(entity, value, context=context)
            identity = named_identity(record, value, entity)
            evidence = await self.variants.civic(identity["name"], entity, **params)
            return {**evidence, "qualified_identity": identity}
        if entity == "drug" and source == "ema":
            return await self.regulatory.ema(value, name)
        if entity == "drug" and source == "who":
            return await self.regulatory.who(value)

        if entity == "gene":
            if name in {"expression", "eqtl", "sqtl", "transcripts", "exons"}:
                if ("gene", value, request.species) in context:
                    gene = await self.record("gene", value, species=request.species, context=context)
                    value = gene["ensembl_id"]
                    if not value:
                        raise ResearchError(
                            "unresolved_identity",
                            "Shared GTEx enrichment requires one exact Ensembl gene identity.",
                        )
                args = {
                    "gene_id": value,
                    "limit": 25,
                    **params,
                    "dataset_id": request.source_versions.get("gtex", "gtex_v10"),
                }
                if name == "expression":
                    return await self.adapter(
                        "gtex", "query_expression", query_type=args.pop("query_type", "gene_median"), **args
                    )
                if name in {"transcripts", "exons"}:
                    return await self.adapter(
                        "gtex",
                        "get_annotation",
                        entity_type="transcript" if name == "transcripts" else "exon",
                        entity_id=args.pop("gene_id"),
                        **args,
                    )
                return await self.adapter(
                    "gtex",
                    "query_qtl",
                    analysis_mode=args.pop("analysis_mode", "gene_associations"),
                    qtl_type=name,
                    **args,
                )
            # Every remaining gene section uses one exact identity. Providers
            # expecting symbols receive symbols; stable-ID fields stay typed.
            gene = await self.record("gene", value, species=request.species, context=context)
            value = gene["qualified_identity"]["symbol"]
            if name in {"target_evidence", "diseases", "druggability", "genetics", "hpa", "go"}:
                if name == "go":
                    return gene.get("go", {})
                ensembl = gene.get("ensembl_id")
                if not ensembl:
                    raise ResearchError(
                        "unresolved_identity", "This section requires one exact Ensembl gene identity."
                    )
                if name == "hpa":
                    if public_release_active():
                        from .hpa_public import acquire

                        return await acquire(self.http, ensembl)
                    return await self.adapter("protein-atlas", "get_expression_data", ensembl_id=ensembl)
                if name == "genetics":
                    from .opentargets_workflows import qualified_gene_genetics

                    value = await self.adapter(
                        "opentargets",
                        "query_genetics",
                        query_type="study",
                        gene_id=ensembl,
                        include_credible_sets=True,
                        limit=params.get("limit", 10),
                        page_index=params.get("page", 0),
                    )
                    result = qualified_gene_genetics(
                        value, gene, ensembl, limit=params.get("limit", 10), page_index=params.get("page", 0)
                    )
                    if result["continuation"] is not None:
                        result["continuation"]["arguments"].update(
                            id=request.id,
                            species=request.species,
                            sources=request.sources,
                            freshness=request.freshness,
                        )
                    return result
                if name == "druggability" and public_release_active():
                    from .opentargets import public_tractability

                    return await public_tractability(self.http, gene["qualified_identity"], ensembl)
                if name == "target_evidence" and public_release_active():
                    from .opentargets import public_target_evidence

                    return await public_target_evidence(self.http, gene["qualified_identity"], ensembl)
                from .opentargets import disease_associations, druggability, target_profile

                async def acquired_target():
                    payload = await self.adapter(
                        "opentargets",
                        "get_entity",
                        entity_type="target",
                        entity_id=ensembl,
                        sections=["identity", "biology", "safety", "tractability"],
                        include_associations=True,
                        association_limit=10,
                    )
                    return target_profile(payload, gene["qualified_identity"], ensembl)

                data = await once(
                    context,
                    ("opentargets", ensembl),
                    acquired_target,
                )
                if name == "diseases":
                    return disease_associations(data)
                if name == "druggability":
                    return druggability(data)
                return data
            if name == "pathways":
                if public_release_active() and request.species != 9606:
                    raise gated()
                return await self.adapter(
                    "reactome", "find_pathways_by_gene", gene=value, species=str(request.species)
                )
            if name == "protein":
                from .gene_proteins import FIELDS, qualified_proteins

                if public_release_active() and request.species != 9606:
                    raise gated("uniprot", message="Hosted UniProt gene-to-protein lookup requires a human gene.")
                # Only this qualified route reads stable cross-references, then
                # projects the verified join before the result can be cached.
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
                    raise ResearchError("unresolved_identity", "No usable primary gene symbol for UniProt lookup.")
                rows = await self.adapters.call("uniprot", "query_proteins", {
                    "query": f"gene_exact:{value} AND organism_id:{request.species}",
                    "query_type": "advanced", "fields": FIELDS, "limit": 10,
                })
                return qualified_proteins(rows, gene["qualified_identity"])
            if name == "constraint":
                from .gnomad import constraint

                return await constraint(self.http, gene["qualified_identity"])
            if name == "clingen":
                from .clingen import gene_candidates

                if not gene["qualified_identity"]["hgnc_id"]:
                    raise ResearchError(
                        "unresolved_identity", "ClinGen gene matching requires a qualified HGNC identity."
                    )
                rows = await self.http.get(
                    "https://search.clinicalgenome.org/api/genes/look/" + segment(value)
                )
                return gene_candidates(rows, gene["qualified_identity"])
            if name == "gencc":
                return await self.gencc(value)
        if entity == "variant":
            if name == "eve":
                from .eve import acquire

                return await acquire(self.http, value, request.assembly)
            if name == "predictions":
                from .alphamissense import acquire

                return await acquire(self.http, value, request.assembly)
            if name in {"oncokb", "hotspots"}:
                kind, identity = self.variants.validate(value)
                if kind != "protein":
                    raise ResearchError(
                        "unresolved_identity", "This section requires gene plus protein change."
                    )
                if name == "oncokb":
                    if "oncokb" not in os.getenv("UBI_LICENSED_SOURCES", "").split(",") or not os.getenv(
                        "ONCOKB_TOKEN"
                    ):
                        raise ResearchError(
                            "source_unavailable", "OncoKB requires a licensed configured account."
                        )
                    return await self.http.get(
                        "https://www.oncokb.org/api/v1/annotate/mutations/byProteinChange",
                        params={"hugoSymbol": identity["gene"], "alteration": identity["change"]},
                        headers={"Authorization": "Bearer " + os.environ["ONCOKB_TOKEN"]},
                    )
                if public_release_active():
                    from .cancer_hotspots import lookup

                    return await lookup(self.http, identity)
                rows = await self.http.get(
                    "https://www.cancerhotspots.org/api/hotspots/single/byGene/" + segment(identity["gene"])
                )
                position = int(identity["change"][1:-1])
                return {
                    "records": [
                        r
                        for r in rows
                        if str(r.get("residue", "")).strip() in {str(position), identity["change"][:-1]}
                        or r.get("aminoAcidPosition", {}).get("start") == position
                    ],
                    "identity": identity,
                    "interpretation": "Residue recurrence across a source cohort; it is not an exact allele prevalence or clinical classification.",
                }
            if name == "civic":
                return await self.variants.civic(value, assembly=request.assembly, **params)
            if name == "gwas":
                limit = params.get("limit", 10)
                return await self.gwas(
                    identifier(value, r"rs[1-9]\d*", "GWAS variant evidence requires a dbSNP rsID."),
                    limit=limit,
                    offset=params.get("page", 0) * limit,
                    include_page=True,
                )
            if name == "clinvar":
                from .clinvar import assertions

                return await assertions(self.variants, value, request.assembly)
            if name == "population":
                from .gnomad import direct_population_identity

                direct = direct_population_identity(value, request.assembly)
                if direct is not None:
                    # The returned allele and assembly are checked before evidence is emitted.
                    return await self.variants.population({"identity": direct})
            record = await self.record("variant", value, assembly=request.assembly, context=context)
            if record.get("resolution") != "exact":
                raise ResearchError(
                    "ambiguous_identifier"
                    if record.get("resolution") == "ambiguous"
                    else "unresolved_identity",
                    "Exact allele resolution is required for this section.",
                )
            if name == "population":
                return await self.variants.population(record)
            annotation = record["annotation"]
            if name == "conservation":
                return {
                    k: annotation.get("dbnsfp", {}).get(k)
                    for k in ["gerp", "phylop100way_vertebrate", "phastcons100way_vertebrate"]
                    if annotation.get("dbnsfp", {}).get(k) is not None
                }
            if name in {"clinvar", "cosmic", "cgi"}:
                return annotation.get(name, {})
            if name == "cbioportal":
                return await self.cbioportal(record, params)
        if entity == "article":
            if name in {"fulltext", "assets"}:
                return await self.literature.fulltext(
                    value,
                    view="assets" if name == "assets" else params.get("view", "outline"),
                    source=source or "europepmc",
                    **{k: v for k, v in params.items() if k != "view"},
                )
            if name == "indexing":
                data = await self.literature.get(value, "pubmed")
                return {
                    k: data[k]
                    for k in ["mesh", "publication_types", "is_retracted", "author_records"]
                    if k in data
                }
            if name == "annotations":
                return await self.annotations(value)
        if entity == "trial":
            if name == "arms" and public_release_active():
                return await self.trial_arms(value)
            data = await self.record("trial", value, context=context)
            raw = data.get("study", data)
            protocol = raw.get("protocolSection", raw.get("protocol", {}))
            mapping = {
                "eligibility": "eligibilityModule",
                "contacts": "contactsLocationsModule",
                "locations": "contactsLocationsModule",
                "outcomes": "outcomesModule",
                "arms": "armsInterventionsModule",
                "references": "referencesModule",
            }
            module = protocol.get(mapping[name])
            if not module:
                raise ResearchError(
                    "source_unavailable",
                    "The requested trial protocol module was not supplied; no absence can be inferred.",
                )
            if public_release_active():
                return {**module, "source_release": data["source_release"], "url": data["url"]}
            return module
        if entity == "drug":
            value = value.strip()
            if name == "label" and source == "dailymed":
                return await self.regulatory.daily_med(value)
            if name in {"label", "regulatory", "safety", "shortage"}:
                endpoint = {
                    "label": "drug/label",
                    "regulatory": "drug/drugsfda",
                    "safety": "drug/event",
                    "shortage": "drug/shortages",
                }[name]
                field = (
                    "patient.drug.medicinalproduct"
                    if name == "safety"
                    else "generic_name"
                    if name == "shortage"
                    else "openfda.generic_name"
                )
                query = f'{field}:"{value.replace(chr(34), "")}"'
                if name == "label":
                    return {
                        "records": await self.fda(endpoint, query, limit=1),
                        "coverage": {
                            "record_limit": 1,
                            "scope": "One matching manufacturer-submitted SPL label record; not all manufacturers or proof of latest approved labeling.",
                        },
                    }
                return await self.fda(endpoint, query)
            if name in {"targets", "indications", "interactions"}:
                operation = {
                    "targets": "get_drug_targets",
                    "indications": "get_disease_associations",
                    "interactions": "get_drug_interactions",
                }[name]
                return await self.adapter(
                    "mychem", operation, **{"chemical_id" if name == "indications" else "drug_id": value}
                )
            if name == "approvals":
                if public_release_active():
                    return await self.record("drug", value, context=context, source="orange-book")
                result = await self.adapter("orange-book", "search_products", ingredient=value, limit=25)
                return {**result, "warnings": [
                    *result.get("warnings", []),
                    "Orange Book ingredient matching covers names containing the ingredient term, including possible salts and combinations. Verify the product ingredient and application.",
                    "Orange Book coverage is not a complete biologic approval inventory. An empty result does not establish lack of approval; biologics may be licensed under a BLA and listed in FDA's Purple Book. The regulatory section supplies separately scoped FDA records."
                ]}
        if entity == "disease":
            if name in {"genes", "phenotypes", "models"}:
                identifier(
                    value,
                    r"(?:MONDO|OMIM|DOID|ORPHANET):\d+",
                    "Monarch requires a qualified disease identifier; resolve names first.",
                )
                return await monarch.associations(self.http, value, name)
            if name == "pathways":
                payload = await self.record("disease", value, context=context)
                disease_identity = self.disease_identity(value, payload)
                label = disease_identity["label"]
                result = await self.adapter("reactome", "find_pathways_by_disease", disease=label)
                for row in result.get("records", []):
                    description = row.get("description", [])
                    text = description if isinstance(description, str) else " ".join(str(value) for value in (description or []))
                    row["disease_label_match"] = (
                        "name" if label.casefold() in str(row.get("name", "")).casefold()
                        else "description" if label.casefold() in text.casefold()
                        else "index_only"
                    )
                result.get("records", []).sort(key=lambda row: {"name": 0, "description": 1, "index_only": 2}[row["disease_label_match"]])
                return {
                    **result,
                    "disease_identity": disease_identity,
                    "warnings": [
                        *result.get("warnings", []),
                        "Preferred-label text matches are discovery candidates, not verified ontology-to-pathway associations.",
                        "Each candidate labels whether the disease phrase matches its name, description, or only the search index; index-only matches are weaker discovery leads.",
                    ],
                }
            if name in {"variants", "prevalence", "survival", "clinical_features"}:
                operation = {
                    "variants": "get_disease_variants",
                    "prevalence": "get_disease_prevalence",
                    "survival": "get_disease_prognosis",
                    "clinical_features": "get_diagnostic_criteria",
                }[name]
                return await self.adapter("mydisease", operation, disease_id=value)
        if entity == "pathway":
            if public_release_active() and not value.startswith("R-HSA-"):
                raise gated("reactome")
            result = await self.adapter(
                "reactome",
                "get_pathway_info",
                pathway_id=value,
                detail_level="participants" if name == "genes" else "hierarchy",
            )
            if public_release_active():
                from ..public_release import project_reactome_members

                return project_reactome_members(value, name, result)
            return result
        if entity == "pgx":
            return await self.pgx(value, name)
        if entity == "protein":
            if name == "domains":
                interpro.accession(value)
                identity = interpro.protein_identity(
                    await self.record("protein", value, context=context), value, request.species
                )
                if params.get("length") is not None and identity["length"] != params["length"]:
                    raise ResearchError(
                        "identity_mismatch", "UniProt sequence length changed during InterPro continuation."
                    )
                return await interpro.acquire(
                    self.http,
                    identity,
                    limit=params.get("limit", 25),
                    after=params.get("after"),
                    scanned=params.get("scanned", 0),
                    total=params.get("total"),
                    release=params.get("release"),
                    seen=params.get("seen", ()),
                )
            if name == "complexes":
                identity = complexportal.protein_identity(
                    await self.record("protein", value, context=context), value, request.species
                )
                return await complexportal.acquire(self.http, identity, **params)
            if name == "structures":
                if public_release_active():
                    from uniprot_mcp.server import public_references

                    if request.species != 9606:
                        raise ResearchError("unsupported_species", "Hosted structure links require a human protein.")
                    record = await public_references(value, "xref_pdb", "PDB")
                    rows = record["uniProtKBCrossReferences"]
                    return {
                        "primary_accession": record["primaryAccession"], "source_release": record["source_release"],
                        "url": f"https://www.uniprot.org/uniprotkb/{record['primaryAccession']}/entry",
                        "records": rows,
                        "warnings": [] if rows else ["UniProt supplied no PDB cross-references for this entry."],
                    }
                data = await self.record("protein", value, context=context)
                return [
                    r
                    for r in data.get("uniProtKBCrossReferences", [])
                    if r.get("database") in {"PDB", "AlphaFoldDB"}
                ]
        if entity == "diagnostic":
            if name == "regulatory":
                return await self.fda(
                    "device/510k",
                    f'k_number:"{identifier(value, r"K\d{6}", "Device clearance lookup requires a K number.")}"',
                )
            data = await self.record("diagnostic", value)
            return [{k: v for k, v in row.items() if k in {"uid", "name", name}} for row in data]
        if entity == "adverse_event":
            data = await once(context, ("faers", value), lambda: self.record(entity, value))
            rows = []
            for row in data:
                patient = row.get("patient", {})
                if name == "reactions":
                    rows.extend(patient.get("reaction", []))
                elif name == "concomitant":
                    rows.extend(r for r in patient.get("drug", []) if r.get("drugcharacterization") == "2")
                elif name == "outcomes":
                    rows.append({k: v for k, v in row.items() if k.startswith("serious")})
                else:
                    rows.append(
                        {
                            "safetyreportid": value,
                            "interpretation": "Spontaneous reports do not establish causality, incidence or comparative drug safety.",
                        }
                    )
            return rows
        if entity == "patent":
            return await self.adapters.extensions.call(
                "patents", "get", {"publication": value, "section": name}
            )
        if name == "civic":
            return await self.variants.civic(
                value,
                entity,
                entrez_id=gene["qualified_identity"].get("entrez_id") if entity == "gene" else None,
                **params,
            )
        if name == "diagnostics":
            return await self.ncbi_summary("gtr", value)
        if name == "funding":
            result = await self.http.post(
                "https://api.reporter.nih.gov/v2/projects/search",
                {
                    "criteria": {
                        "advanced_text_search": {
                            "operator": "and",
                            "search_field": "all",
                            "search_text": value,
                        }
                    },
                    "offset": 0,
                    "limit": 10,
                },
            )
            rows = collection(result, ("results",))
            if public_release_active():
                fields = ("appl_id", "project_num", "core_project_num", "fiscal_year", "award_amount",
                          "project_start_date", "project_end_date", "budget_start", "budget_end")
                rows = [{**selected_fields(row, fields),
                         **({"url": f"https://reporter.nih.gov/project-details/{row['appl_id']}"}
                            if type(row.get("appl_id")) is int else {})} for row in rows]
            return {
                "records": rows,
                "warnings": [
                    "Name-based co-mention discovery of funded projects does not prove a gene or disease relationship."
                ],
            }
        if name == "interactions":
            if public_release_active() and request.species != 9606:
                raise gated()
            response = await self.http.get(
                "https://string-db.org/api/json/network",
                params={
                    "identifiers": value,
                    "species": request.species,
                    "add_nodes": ADDED_NODES,
                    "network_type": "functional",
                    "caller_identity": "biomedmcp",
                },
            )
            return network(response, symbol=value, species=request.species)
        if name == "disgenet":
            if "disgenet" not in os.getenv("UBI_LICENSED_SOURCES", "").split(",") or not os.getenv(
                "DISGENET_API_KEY"
            ):
                raise ResearchError("source_unavailable", "DISGENET requires a licensed configured account.")
            return await self.http.get(
                "https://api.disgenet.com/api/v1/gda/summary",
                params={
                    "gene_symbol" if entity == "gene" else "disease": value,
                    "page_number": 0,
                    "page_size": 25,
                },
                headers={"Authorization": "Bearer " + os.environ["DISGENET_API_KEY"]},
            )
        raise ResearchError("unknown_section", "Section has no native implementation.")

    async def gencc(self, gene):
        from .gencc import acquire

        return await acquire(self.http, gene)

    async def annotations(self, value):
        kind, parsed = article_id(value)
        if kind not in {"pmid", "pmcid"}:
            raise ResearchError(
                "invalid_identifier", "PubTator annotations require a PMID or PMCID; resolve DOI first."
            )
        return await self.http.get(
            f"{PUBTATOR}/publications/export/biocjson",
            params={"pmids" if kind == "pmid" else "pmcids": parsed},
        )

    async def cbioportal(self, record, params):
        # Public cohort denominator and profile are always explicit.
        if not params.get("molecular_profile_id") or not params.get("sample_list_id"):
            raise ResearchError(
                "missing_cohort", "cBioPortal requires molecular_profile_id and sample_list_id."
            )
        annotations = record.get("annotation", {})
        entrez = (annotations.get("dbnsfp") or {}).get("genename")
        if not isinstance(entrez, str):
            raise ResearchError("unresolved_identity", "A single gene is required for the cohort lookup.")
        gene = await self.gene(entrez)
        data = await self.http.post(
            f"https://www.cbioportal.org/api/molecular-profiles/{segment(params['molecular_profile_id'])}/mutations/fetch",
            {"sampleListId": params["sample_list_id"], "entrezGeneIds": [int(gene["entrezgene"])]},
        )
        identity = record.get("identity", {})
        change = identity.get("change") if isinstance(identity, dict) else None
        if not change:
            raise ResearchError(
                "unresolved_identity", "Cohort variant evidence requires exact protein identity."
            )
        rows = [r for r in data if r.get("proteinChange") == change]
        return {
            "records": rows,
            "molecular_profile_id": params["molecular_profile_id"],
            "sample_list_id": params["sample_list_id"],
            "interpretation": "Matched mutation records; cohort prevalence requires an assayed-sample denominator.",
        }

    async def variant_structure(self, record):

        identity = record.get("identity") or {}
        if not isinstance(identity, dict) or not identity.get("gene") or not identity.get("change"):
            raise ResearchError(
                "unresolved_identity", "Structure mapping requires an exact gene/protein change."
            )
        gene = identity["gene"]
        change = identity["change"]
        if not isinstance(change, str) or not re.fullmatch(r"[A-Z][1-9][0-9]*[A-Z*]", change):
            raise ResearchError(
                "invalid_identifier", "Structure mapping requires a positive protein residue substitution."
            )
        position = int(change[1:-1])
        found = await self.adapter(
            "uniprot",
            "query_proteins",
            query=f"gene_exact:{gene} AND organism_id:9606 AND reviewed:true",
            query_type="advanced",
            limit=10,
            include_sequence=True,
            include_features=True,
            fields=["accession", "id", "gene_names", "length", "xref_pdb", "xref_alphafolddb", "xref_refseq"],
        )
        rows = found.get("results", [])
        if len(rows) != 1:
            raise ResearchError(
                "ambiguous_identifier", "Select one reviewed UniProt protein before mapping this residue."
            )
        protein = rows[0]
        sequence = protein.get("sequence", {}).get("value", "")
        if position > len(sequence) or sequence[position - 1] != change[0]:
            raise ResearchError(
                "identity_mismatch",
                "Requested reference amino acid does not match the selected UniProt sequence.",
            )
        accession = protein["primaryAccession"]
        structures = []
        for ref in protein.get("uniProtKBCrossReferences", []):
            if ref.get("database") == "PDB":
                properties = {p["key"]: p["value"] for p in ref.get("properties", [])}
                ranges = [
                    (int(a), int(b)) for a, b in re.findall(r"=(\d+)-(\d+)", properties.get("Chains", ""))
                ]
                structures.append(
                    {
                        "pdb_id": ref["id"],
                        "chains": properties.get("Chains"),
                        "method": properties.get("Method"),
                        "resolution": properties.get("Resolution"),
                        "covers_requested_sequence_position": any(a <= position <= b for a, b in ranges)
                        if ranges
                        else None,
                    }
                )
        qualified = interpro.protein_identity(found, accession, 9606)
        if not any(g.get("geneName", {}).get("value") == gene for g in protein.get("genes", [])):
            raise ResearchError("identity_mismatch", "Selected UniProt gene does not match the variant gene.")
        matches, acquired, page = [], [], None
        statuses = {"uniprot": {"outcome": "data", "sources": ["uniprot"]}}
        state = {"scanned": 0, "seen": []}
        total, release, after = None, None, None
        for _ in range(4):
            try:
                page = await interpro.acquire(
                    self.http,
                    qualified,
                    after=after,
                    scanned=state["scanned"],
                    total=total,
                    release=release,
                    seen=state["seen"],
                )
            except ResearchError as error:
                statuses["interpro"] = {
                    "outcome": "partial" if acquired else "unavailable",
                    "sources": ["interpro"] if acquired else [],
                    "error": error.as_dict(),
                }
                page = None
                break
            acquired.extend(page["records"])
            matches.extend(interpro.overlaps(page, position))
            total, release = page["coverage"]["total_entries"], page["source_release"]
            statuses["interpro"] = {"outcome": "data" if matches else "empty", "sources": ["interpro"]}
            if page["_provider_page"]["exhausted"]:
                break
            state = {
                "scanned": state["scanned"] + len(page["records"]),
                "seen": [*state["seen"], *[r["metadata"]["accession"] for r in page["records"]]],
            }
            after = page["_provider_page"]["continuation"]
            statuses["interpro"]["outcome"] = "partial"
        continuation = None
        if page is not None and not page["_provider_page"]["exhausted"]:
            # Reuse ordinary protein continuation without replaying this prefix.
            continuation = {
                **page,
                "records": acquired,
                "_provider_page": {**page["_provider_page"], "raw_count": len(acquired)},
            }
        domains = [match for match in matches if match["entry_type"] == "domain"]
        return {
            "identity": identity,
            "protein": {"accession": accession, "length": len(sequence)},
            "position": position,
            "reference_amino_acid": change[0],
            "alternate_amino_acid": change[-1],
            "position_confidence": "Reference residue verified on the selected canonical sequence; transcript/isoform mapping is not inferred.",
            "domains": domains,
            "interpro_matches": matches,
            "interpro_coverage": {
                "acquired_entries": len(acquired),
                "total_entries": total,
                "complete": page is not None and page["_provider_page"]["exhausted"],
                "source_release": release,
                "interpretation": "Predicted entry fragment overlaps, preserving entry type; no variant effect or experimental function is inferred. Accession/species/length agree; identical UniProt and InterPro sequence releases are not established.",
            },
            "_interpro_continuation": continuation,
            "structures": structures,
            "alphafold_url": f"https://alphafold.ebi.ac.uk/entry/{accession}",
            "coordinate_system": "1-based UniProt sequence; experimental PDB author residue numbering is not mapped.",
            "section_outcomes": statuses,
            "sources": ["myvariant", "uniprot", *(["interpro"] if acquired or page is not None else [])],
        }
