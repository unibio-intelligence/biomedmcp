"""Native source-aware literature acquisition, ranking, identity and article reading.

Provider acquisition, ranking and article reading run in Python. Regression
cases use synthetic provider responses.
"""

import math
import os
import re
from calendar import month_abbr, monthrange
from collections import Counter
from datetime import date
from urllib.parse import quote, unquote, urlsplit

from pydantic import ValidationError

from ..contracts import FulltextWindow
from ..errors import ResearchError, invalid_parameters
from ..evidence import article_identifiers, deduplicate_articles
from ..pagination import numeric_total, page_payload
from ..public_release import active as public_release_active
from ..public_release import project_citation
from ..scientific_records import epmc_flag, literature_record, source_count, source_pmid
from .http import ProviderHTTP, segment
from .shapes import collection, invalid_shape

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
PUBTATOR = "https://www.ncbi.nlm.nih.gov/research/pubtator3-api"
SOURCES = ("pubmed", "europepmc", "pubtator", "litsense2")
FILTERS = {
    "pubmed": {
        "gene",
        "disease",
        "drug",
        "date_from",
        "date_to",
        "date_basis",
        "author",
        "journal",
        "article_type",
        "sort",
    },
    "europepmc": {
        "gene",
        "disease",
        "drug",
        "date_from",
        "date_to",
        "author",
        "journal",
        "article_type",
        "open_access",
        "no_preprints",
        "sort",
    },
    "pubtator": {"gene", "disease", "drug"},
    "litsense2": {"gene", "disease", "drug"},
}


def terms(query, filters):
    return " ".join(
        [
            query,
            *([filters["gene"]] if filters.get("gene") else []),
            *filters.get("disease", []),
            *filters.get("drug", []),
        ]
    )


def plan_sources(filters, query=None):
    from ..public_release import GRANTS

    selected = filters.get("source") or "all"
    if selected not in {*SOURCES, "all"}:
        raise ResearchError("unsupported_source", "Article source must be all, " + ", ".join(SOURCES))
    active = {
        k
        for k, v in filters.items()
        if v not in (None, [], False) and k not in {"source", "species", "ranking_mode", "include_retracted"}
    }
    if filters.get("sort") == "relevance":
        active.discard("sort")
    candidates = list(SOURCES[:-1]) if selected == "all" else [selected]
    if selected == "all" and public_release_active():
        candidates = [source for source in candidates if "search" in GRANTS.get(source, ())]
    if exact_article_query(query):
        candidates = [source for source in candidates if source in {"pubmed", "europepmc"}]
        if not candidates:
            raise ResearchError(
                "unsupported_source", "Exact article searches use PubMed or Europe PMC.",
                correction="Set filters.source to pubmed for PubMed records, or europepmc for Europe PMC records.",
            )
    if filters.get("date_basis") in {"online", "print"} and not (filters.get("date_from") or filters.get("date_to")):
        raise ResearchError(
            "invalid_parameters", "An online or print publication date filter needs a date bound.",
            details=[{"path": "$.filters.date_basis", "constraint": "requires_date_bound"}],
        )
    if filters.get("date_basis") == "provider":
        active.discard("date_basis")
    eligible = [
        s
        for s in candidates
        if active <= FILTERS[s]
        and not (filters.get("sort") == "citations" and s == "pubmed")
    ]
    if not eligible:
        raise ResearchError(
            "unsupported_filter",
            "The selected source cannot honor these filters; inspect get_capabilities(entity='article').",
        )
    if selected != "all" and eligible != candidates:
        raise ResearchError("unsupported_filter", "The selected source cannot honor these filters.")
    provider_date = filters.get("sort") == "date" and filters.get("ranking_mode") == "provider" and len(eligible) == 1
    if filters.get("ranking_mode") and filters.get("sort") not in (None, "relevance") and not provider_date:
        raise ResearchError("invalid_parameters", "Ranking mode requires sort=relevance.")
    return eligible


def article_id(value):
    value = value.strip()
    if "://" in value:
        try:
            url = urlsplit(value)
        except ValueError:
            url = None
        if url is not None and url.scheme == "https":
            path = unquote(url.path)
            if url.netloc.casefold() in {"doi.org", "dx.doi.org"}:
                value = "doi:" + path.removeprefix("/")
            elif url.netloc.casefold() == "pubmed.ncbi.nlm.nih.gov" and re.fullmatch(r"/[1-9]\d*/?", path):
                value = "pmid:" + path.strip("/")
            elif url.netloc.casefold() in {"pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"}:
                match = re.fullmatch(r"/(?:pmc/)?articles/(PMC[1-9]\d*)/?", path, re.IGNORECASE)
                if match:
                    value = match.group(1)
    qualified_pmid = re.fullmatch(r"PMID(?:\s*[:=#,-]\s*|\s+)([1-9][0-9]*)[.,;]?", value, re.IGNORECASE)
    if qualified_pmid:
        return "pmid", qualified_pmid.group(1)
    if bare_pmid := re.fullmatch(r"([1-9][0-9]*)[.,;]?", value):
        return "pmid", bare_pmid.group(1)
    pmcid = re.fullmatch(r"(?:PMCID:\s*)?(PMC[1-9]\d*)", value, re.IGNORECASE)
    if pmcid:
        return "pmcid", pmcid.group(1).upper()
    doi = re.fullmatch(r'(?:DOI:\s*)?(10\.\d{4,9}/[^\s"\\\x00-\x1f\x7f]+)', value, re.IGNORECASE)
    if doi:
        return "doi", doi.group(1).lower()
    raise ResearchError(
        "invalid_identifier", "Use a PMID, PMCID or DOI.",
        correction="Use PMID:28304224, PMC9736953, a bare DOI, or a DOI, PubMed or PMC citation URL.",
        details=[{"path": "$.id", "constraint": "article_identifier"}],
    )


def exact_article_query(query):
    if not query or query.strip().isdigit():
        return None
    try:
        return article_id(query)
    except ResearchError:
        return None


def identifier_expression(identity, source):
    kind, value = identity
    if source == "pubmed":
        return f"{value}[PMID]" if kind == "pmid" else f'"{value}"[Article Identifier]'
    if kind == "pmid":
        return f'EXT_ID:"{value}" AND SRC:MED'
    return f"PMCID:{value}" if kind == "pmcid" else f'DOI:"{value}"'


def qualified_articles(rows, identity):
    kind, value = identity
    exact = [row for row in rows if str(row.get(kind, "")).casefold() == value.casefold()]
    if rows and not exact:
        raise ResearchError("invalid_source_response", "Provider results did not confirm the requested article identifier.")
    return exact


def publication_date(node, basis):
    if node is None:
        return None
    raw = node.findtext("MedlineDate")
    if raw:
        return {"basis": basis, "value": raw, "precision": "provider_text"}
    year, month, day = (node.findtext(field) for field in ("Year", "Month", "Day"))
    season = node.findtext("Season")
    if not year:
        return None
    if season:
        return {"basis": basis, "value": f"{year} {season}", "precision": "provider_text"}
    try:
        m = int(month) if month and month.isdecimal() else (
            list(month_abbr).index(month.title()[:3]) if month else 1
        )
        normalized = date(int(year), m, int(day) if day else 1).isoformat()
    except ValueError:
        return {"basis": basis, "value": " ".join(filter(None, (year, month, day))), "precision": "provider_text"}
    return {
        "basis": basis,
        "value": normalized if day else normalized[:7] if month else normalized[:4],
        "precision": "day" if day else "month" if month else "year",
    }


def pubmed_dates(entry, article, book):
    nodes = [
        (article.find("./Book/PubDate" if book else "./Journal/JournalIssue/PubDate"), "issue"),
        *((node, "online") for node in article.findall("./ArticleDate[@DateType='Electronic']")),
        *((node, "online") for node in entry.findall("./PubmedData/History/PubMedPubDate[@PubStatus='epublish']")),
        *((node, "print") for node in entry.findall("./PubmedData/History/PubMedPubDate[@PubStatus='ppublish']")),
    ]
    if article.get("PubModel") in {"Print", "Print-Electronic", "Electronic-Print"}:
        nodes.append((nodes[0][0], "print"))
    records = []
    for node, basis in nodes:
        value = publication_date(node, basis)
        if value and value not in records:
            records.append(value)
    return records


def date_filter_basis(source, filters):
    if not (filters.get("date_from") or filters.get("date_to")):
        return None
    return {
        "pubmed": {"online": "pubmed_electronic_publication_date", "print": "pubmed_print_publication_date"}.get(
            filters.get("date_basis"), "pubmed_publication_date_index"
        ),
        "europepmc": "europe_pmc_first_publication_date",
    }.get(source)


def date_interval(publication):
    value = publication["value"]
    precision = publication["precision"]
    if precision == "year":
        return value + "-01-01", value + "-12-31"
    if precision == "month":
        year, month = (int(part) for part in value.split("-"))
        return value + "-01", f"{value}-{monthrange(year, month)[1]:02}"
    return (value, value) if precision == "day" else None


def date_sort_start(publication):
    if interval := date_interval(publication):
        return interval[0]
    # Preserve the provider's wording and use only the year it actually gave.
    if publication["precision"] == "provider_text":
        year = re.match(r"([1-9][0-9]{3})(?![0-9])", publication["value"])
        if year:
            return year[1] + "-01-01"
    return ""


def explain_publication_dates(row, source, filters):
    dates = row.get("publication_dates", [])
    order = "earliest_publication" if source == "pubmed" else "first_publication"
    known = [(date_interval(item), item) for item in dates if date_interval(item)]
    if filters.get("sort") == "date":
        if filters.get("_provider_date_order"):
            row["publication_date_orders"] = [{"source": source, "rule": "provider_publication_date_order"}]
        else:
            earliest = min(dates, key=date_sort_start) if dates and all(map(date_sort_start, dates)) else None
            row["publication_date_orders"] = [{"source": source, "rule": order, "earliest_reported_date": earliest}]
    rule = date_filter_basis(source, filters)
    if not rule:
        return
    lower = filters.get("date_from") or "1800-01-01"
    upper = filters.get("date_to") or "3000-01-01"
    basis = filters.get("date_basis")
    print_dates = [interval for interval, item in known if item["basis"] == "print"]
    matches = [
        item for interval, item in known
        if lower <= interval[0] <= interval[1] <= upper
        and (basis not in {"online", "print"} or item["basis"] == basis)
        and not (
            source == "pubmed" and basis not in {"online", "print"} and item["basis"] == "online"
            and print_dates and max(end for _, end in print_dates) < interval[0]
        )
    ]
    row["publication_date_matches"] = [{"source": source, "rule": rule, "reported_dates_in_range": matches}]


def normalize_epmc(row):
    if (
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not row["id"]
        or not isinstance(row.get("source"), str)
    ):
        invalid_shape()
    author_list = row.get("authorList", {})
    if (
        not isinstance(author_list, dict)
        or not isinstance(author_list.get("author", []), list)
        or any(not isinstance(author, dict) for author in author_list.get("author", []))
    ):
        invalid_shape()
    pmid = str(row.get("id", "")) if row.get("source") == "MED" else row.get("pmid")
    record = literature_record(
        {
            "pmid": pmid or None,
            "pmcid": row.get("pmcid"),
            "doi": row.get("doi"),
            "title": row.get("title"),
            "abstract": row.get("abstractText"),
            "date": row.get("firstPublicationDate") or row.get("pubYear"),
            "publication_dates": [
                {"value": row["firstPublicationDate"], "basis": "first_publication", "precision": "day"}
            ] if isinstance(row.get("firstPublicationDate"), str) and re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", row["firstPublicationDate"]
            ) else [],
            "authors": [x.get("fullName") for x in row.get("authorList", {}).get("author", [])]
            or ([row["authorString"]] if row.get("authorString") else []),
            "author_completeness": "complete" if row.get("authorList") else "source_limited",
            "author_records": row.get("authorList", {}).get("author", []),
            "journal": row.get("journalTitle") or row.get("journalInfo", {}).get("journal", {}).get("title"),
            "is_open_access": epmc_flag(row.get("isOpenAccess")),
            "is_retracted": epmc_flag(row.get("isRetracted")),
            "citation_count": source_count(row.get("citedByCount"), decimal_text=True),
            "sources": ["europepmc"],
            "url": f"https://europepmc.org/article/{quote(row['source'], safe='')}/{quote(row['id'], safe='')}",
        },
        "europepmc",
        provider_identity=f"{row['source']}:{row['id']}",
    )
    return project_citation(record) if public_release_active() else record


def mined_citation(row, source):
    pmid = source_pmid(row["pmid"]) if row.get("pmid") not in (None, 0, "0") else None
    pmcid = row.get("pmcid") or None
    if pmcid is not None and (not isinstance(pmcid, str) or not re.fullmatch(r"PMC[0-9]+", pmcid)):
        invalid_shape()
    if not pmid and not pmcid:
        invalid_shape()
    url = (
        f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        if pmid else f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    )
    record = literature_record({
        "pmid": pmid, "pmcid": pmcid, "title": row.get("title") if source == "pubtator" else None,
        "sources": [source], "url": url,
    }, source)
    return {**project_citation(record), "content_scope": "bibliographic"}


def validate_epmc_filters(rows, filters):
    """A successful provider response must still honor the requested constraints."""
    for row in rows:
        if not isinstance(row, dict):
            invalid_shape()
        publication_types = row.get("pubTypeList")
        if publication_types is not None and not isinstance(publication_types, dict):
            invalid_shape()
        types = (publication_types or {}).get("pubType", [])
        if not isinstance(types, list):
            invalid_shape()
        if filters.get("no_preprints") and (
            row.get("source") == "PPR"
            or isinstance(types, list) and any(str(t).casefold() in {"preprint", "preprints"} for t in types)
        ):
            raise ResearchError("invalid_source_response", "Europe PMC returned an excluded preprint; no absence can be inferred.")
        if filters.get("open_access") and epmc_flag(row.get("isOpenAccess")) is not True:
            raise ResearchError("invalid_source_response", "Europe PMC did not establish the requested open-access constraint.")
        if filters.get("date_from") or filters.get("date_to"):
            try:
                published = date.fromisoformat(row["firstPublicationDate"])
                lower = date.fromisoformat(str(filters.get("date_from") or "1800-01-01"))
                upper = date.fromisoformat(str(filters.get("date_to") or "3000-01-01"))
                if not lower <= published <= upper:
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                raise ResearchError("invalid_source_response", "Europe PMC did not honor the requested publication-date range.") from None


def rank_articles(rows, query, mode="hybrid", sort="relevance", limit=25, *, retain_overflow=False,
                  date_source=None):
    merged = deduplicate_articles(rows)
    if sort == "date" and date_source:
        # The indexed sort key can differ from individual published date fields.
        # ESearch/cursor position is authoritative across acquired windows.
        ranked = sorted(merged, key=lambda row: (
            row.get("_provider_ranks", {}).get(date_source, math.inf),
            sorted(article_identifiers(row)) or [row.get("title") or ""],
        ))
        for row in ranked:
            row["ranking"] = {"method": "provider", "provider_order_position": row.get("_provider_ranks", {}).get(date_source)}
            row["publication_date_orders"] = [{"source": date_source, "rule": "provider_publication_date_order"}]
        return ranked if retain_overflow else ranked[:limit]
    tokens = set(re.findall(r"\w+", query.casefold()))
    for row in merged:
        words = set(
            re.findall(r"\w+", ((row.get("title") or "") + " " + (row.get("abstract") or "")).casefold())
        )
        lexical = len(tokens & words) / max(1, len(tokens))
        provider_score = sum(1 / (60 + rank) for rank in row.get("_provider_ranks", {}).values())
        if not provider_score:
            provider_score = 1 / (60 + row.get("_provider_rank", 1))
        # Reciprocal-rank fusion is explicit; no pretend locally computed embeddings.
        score = (
            lexical
            if mode == "lexical"
            else provider_score
            if mode == "provider"
            else lexical * 0.5 + provider_score * 30
        )
        row["ranking"] = {
            "method": mode,
            "lexical_overlap": lexical,
            "provider_rank_fusion": provider_score,
            "score": score,
        }

    def key(row):
        stable = sorted(article_identifiers(row)) or [row.get("title") or ""]
        if sort == "date":
            dates = [
                date_sort_start(order["earliest_reported_date"]) for order in row.get("publication_date_orders", [])
                if order.get("earliest_reported_date")
            ]
            return (min(dates) if dates else "", stable[0])
        if sort == "citations":
            return (int(row.get("citation_count") or 0), stable[0])
        return (row["ranking"]["score"], stable[0])

    merged.sort(key=key, reverse=True)
    if sort != "relevance" or len({r.get("primary_source") for r in merged}) < 3:
        return merged if retain_overflow else merged[:limit]
    counts = Counter()
    cap = max(1, math.ceil(limit * 0.4))
    chosen = []
    remaining = []
    for row in merged:
        source = row.get("primary_source")
        if counts[source] < cap:
            chosen.append(row)
            counts[source] += 1
        else:
            remaining.append(row)
    return chosen + remaining if retain_overflow else (chosen + remaining)[:limit]


class Literature:
    def __init__(self, http=None):
        self.http = http or ProviderHTTP()

    async def eutils(self, operation, params, xml=False):
        params = {**params, "tool": "biomedmcp"}
        if os.getenv("NCBI_API_KEY"):
            params["api_key"] = os.environ["NCBI_API_KEY"]
        return await (self.http.xml if xml else self.http.get)(f"{EUTILS}/{operation}.fcgi", params=params)

    async def search_source(
        self, source, query, filters, limit, offset=0, *, continuation=None, include_page=False
    ):
        if source not in SOURCES:
            raise ResearchError("unsupported_source", "Choose an available literature source.")
        def output(rows, **metadata):
            return page_payload(rows, **metadata) if include_page else rows

        identity = exact_article_query(query)
        text = terms(f"({identifier_expression(identity, source)})" if identity else query, filters)
        if source == "pubmed":
            clauses = [f"({text})"]
            for field, tag in [("author", "Author"), ("journal", "Journal")]:
                clauses += [f'"{v.replace(chr(34), "")}"[{tag}]' for v in filters.get(field, [])]
            if filters.get("article_type"):
                clauses.append(f'"{filters["article_type"]}"[Publication Type]')
            params = {
                "db": "pubmed",
                "term": " AND ".join(clauses),
                "retmode": "json",
                "retmax": limit,
                "retstart": offset,
                "sort": "pub date" if filters.get("sort") == "date" else "relevance",
            }
            date_basis = filters.get("date_basis")
            if date_basis in {"online", "print"}:
                tag = {"online": "EPDAT", "print": "PPDAT"}[date_basis]
                lower = (filters.get("date_from") or "1800-01-01").replace("-", "/")
                upper = (filters.get("date_to") or "3000-01-01").replace("-", "/")
                params["term"] += f' AND ("{lower}"[{tag}] : "{upper}"[{tag}])'
            elif filters.get("date_from") or filters.get("date_to"):
                params.update(
                    datetype="pdat",
                    mindate=filters.get("date_from") or "1800",
                    maxdate=filters.get("date_to") or "3000",
                )
            value = await self.eutils("esearch", params)
            ids = collection(value, ("esearchresult", "idlist"), element=str)
            total = numeric_total(value["esearchresult"].get("count"))
            exhausted = offset + len(ids) >= total if total is not None else len(ids) < limit
            if not ids:
                return output(
                    [],
                    raw_count=0,
                    total=total,
                    exhausted=True,
                    exhaustion_basis="total" if total is not None else "short_window",
                )
            root = await self.eutils(
                "efetch", {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}, xml=True
            )
            rows = self.parse_pubmed(root)
            if filters.get("sort") == "date":
                position = {pmid: index for index, pmid in enumerate(ids)}
                if any(row["pmid"] not in position for row in rows):
                    invalid_shape()
                rows.sort(key=lambda row: position[row["pmid"]])
            if identity:
                rows = qualified_articles(rows, identity)
            for row in rows:
                explain_publication_dates(row, source, filters)
            return output(
                rows,
                raw_count=len(ids),
                filtered_count=max(0, len(ids) - len(rows)) if identity else 0,
                total=total,
                exhausted=exhausted,
                next_offset=None if exhausted else offset + len(ids),
                exhaustion_basis="total" if total is not None else "short_window",
            )
        if source == "europepmc":
            clauses = [f"({text})"]
            for field, tag in [("author", "AUTH_FULL"), ("journal", "JOURNAL")]:
                clauses += [f'{tag}:"{v.replace(chr(34), "")}"' for v in filters.get(field, [])]
            if filters.get("article_type"):
                clauses.append(f'PUB_TYPE:"{filters["article_type"]}"')
            if filters.get("open_access"):
                clauses.append("OPEN_ACCESS:Y")
            if filters.get("no_preprints"):
                clauses.append("NOT SRC:PPR")
            if filters.get("date_from") or filters.get("date_to"):
                clauses.append(
                    f"FIRST_PDATE:[{filters.get('date_from') or '1800-01-01'} TO {filters.get('date_to') or '3000-01-01'}]"
                )
            sort = {"date": "FIRST_PDATE_D desc", "citations": "CITED desc"}.get(filters.get("sort"))
            if offset and not continuation:
                raise ResearchError("unsupported_cursor", "Europe PMC requires its returned cursor mark.")
            value = await self.http.get(
                f"{EPMC}/search",
                params={
                    "query": " AND ".join(clauses),
                    "format": "json",
                    "resultType": "core",
                    "pageSize": limit,
                    "cursorMark": continuation or "*",
                    **({"sort": sort} if sort else {}),
                },
            )
            raw_rows = collection(value, ("resultList", "result"))
            validate_epmc_filters(raw_rows, filters)
            rows = [normalize_epmc(r) for r in raw_rows]
            if identity:
                rows = qualified_articles(rows, identity)
            for row in rows:
                explain_publication_dates(row, source, filters)
            token = value.get("nextCursorMark")
            total = numeric_total(value.get("hitCount"))
            exhausted = not token or token == (continuation or "*") or not rows
            if total is not None and offset + len(raw_rows) >= total:
                exhausted = True
            return output(
                rows,
                raw_count=len(raw_rows),
                filtered_count=len(raw_rows) - len(rows),
                total=total,
                exhausted=exhausted,
                continuation=None if exhausted else token,
            )
        if source == "pubtator":
            rows = []
            first = offset // 10 + 1
            last = (offset + limit - 1) // 10 + 1
            for page in range(first, last + 1):
                params = {"text": text, "page": page}
                if filters.get("date_from"):
                    params["start_date"] = filters["date_from"]
                if filters.get("date_to"):
                    params["end_date"] = filters["date_to"]
                value = await self.http.get(f"{PUBTATOR}/search/", params=params)
                rows.extend(collection(value, ("results",)))
            normalized = [
                mined_citation(r, source) if public_release_active() else literature_record(
                    {
                        "pmid": source_pmid(r.get("pmid")),
                        "title": r.get("title"),
                        "abstract": r.get("abstract"),
                        "date": r.get("date"),
                        "sources": [source],
                        "is_retracted": None,
                        "url": f"https://pubmed.ncbi.nlm.nih.gov/{r.get('pmid')}/",
                    },
                    source,
                )
                for r in rows
            ][offset % 10 : offset % 10 + limit]
            exhausted = len(normalized) < limit
            return output(
                normalized,
                raw_count=len(normalized),
                exhausted=exhausted,
                next_offset=None if exhausted else offset + len(normalized),
                exhaustion_basis="short_window",
            )
        value = await self.http.get(
            "https://www.ncbi.nlm.nih.gov/research/litsense2-api/api/sentences/",
            params={"query": text, "rerank": "true"},
        )
        rows = collection(value, ()) if isinstance(value, list) else collection(value, ("results",))
        normalized = [
            mined_citation(r, source) if public_release_active() else literature_record(
                {
                    "pmid": source_pmid(r.get("pmid")),
                    "title": r.get("title"),
                    "abstract": r.get("text") or r.get("sentence"),
                    "sources": [source],
                    "is_retracted": None,
                },
                source,
            )
            for r in rows
        ][offset : offset + limit]
        exhausted = offset + len(normalized) >= len(rows)
        return output(
            normalized,
            raw_count=len(normalized),
            total=len(rows),
            exhausted=exhausted,
            next_offset=None if exhausted else offset + len(normalized),
            exhaustion_basis="bounded_snapshot",
            sort_scope="bounded_snapshot",
        )

    @staticmethod
    def parse_pubmed(root):
        if root.tag != "PubmedArticleSet" or any(
            child.tag not in {"PubmedArticle", "PubmedBookArticle"} for child in root
        ):
            invalid_shape()
        rows = []
        for entry in root:
            book = entry.tag == "PubmedBookArticle"
            citation = entry.find("BookDocument" if book else "MedlineCitation")
            article = citation if book else citation.find("Article") if citation is not None else None
            if article is None:
                invalid_shape()
            flatten = lambda node: "".join(node.itertext()).strip() if node is not None else None
            # ReferenceList also contains ArticleId nodes; never use cited identities.
            id_nodes = (
                entry.findall("./PubmedData/ArticleIdList/ArticleId")
                if not book
                else (
                    article.findall("./ArticleIdList/ArticleId")
                    + entry.findall("./PubmedBookData/ArticleIdList/ArticleId")
                )
            )
            ids = {node.attrib.get("IdType"): node.text for node in id_nodes}
            authors = []
            author_records = []
            for author in article.findall("./AuthorList/Author"):
                name = author.findtext("CollectiveName") or " ".join(
                    filter(None, [author.findtext("ForeName"), author.findtext("LastName")])
                )
                authors.append(name)
                author_records.append(
                    {
                        "name": name,
                        "affiliations": [flatten(n) for n in author.findall("./AffiliationInfo/Affiliation")],
                        "identifiers": [{**n.attrib, "value": n.text} for n in author.findall("Identifier")],
                    }
                )
            types = [
                n.text
                for n in article.findall(
                    "./PublicationType" if book else "./PublicationTypeList/PublicationType"
                )
            ]
            pmid = citation.findtext("PMID")
            if not pmid or not re.fullmatch(r"[1-9][0-9]*", pmid):
                invalid_shape()
            corrections = citation.findall("./CommentsCorrectionsList/CommentsCorrections")
            retraction_links = []
            seen_retractions = set()
            for node in corrections:
                relation = node.get("RefType")
                target = node.findtext("PMID")
                if (relation in {"RetractionIn", "RetractionOf"} and target and re.fullmatch(r"[1-9][0-9]*", target)
                        and (relation, target) not in seen_retractions):
                    seen_retractions.add((relation, target))
                    retraction_links.append({"relationship": relation, "pmid": target,
                                             "url": f"https://pubmed.ncbi.nlm.nih.gov/{target}/"})
            retracted = (
                True
                if "Retracted Publication" in types
                or any(
                    n.attrib.get("RefType") == "RetractionIn"
                    for n in corrections
                )
                else False
                if not book and article.find("./PublicationTypeList") is not None
                else None
            )
            rows.append(
                literature_record(
                    {
                        "pmid": pmid,
                        "pmcid": ids.get("pmc"),
                        "doi": ids.get("doi"),
                        "title": flatten(article.find("ArticleTitle")),
                        "abstract": "\n".join(
                            filter(None, [flatten(n) for n in article.findall("./Abstract/AbstractText")])
                        )
                        or None,
                        "date": article.findtext("./Book/PubDate/Year")
                        if book
                        else (
                            article.findtext("./Journal/JournalIssue/PubDate/Year")
                            or article.findtext("./Journal/JournalIssue/PubDate/MedlineDate")
                        ),
                        "publication_dates": pubmed_dates(entry, article, book),
                        "journal": article.findtext("./Journal/Title"),
                        **(
                            {
                                "publication_form": "book_chapter",
                                "book_title": flatten(article.find("./Book/BookTitle")),
                            }
                            if book
                            else {}
                        ),
                        "authors": authors,
                        "author_records": author_records,
                        "author_completeness": "complete"
                        if article.find("./AuthorList") is not None
                        and article.find("./AuthorList").get("CompleteYN") != "N"
                        else "source_limited",
                        "publication_types": types,
                        "is_retracted": retracted,
                        **({"retraction_links": retraction_links} if retraction_links else {}),
                        "mesh": [flatten(n) for n in citation.findall("./MeshHeadingList/MeshHeading")],
                        "sources": ["pubmed"],
                        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    },
                    "pubmed",
                )
            )
        return [project_citation(row) for row in rows] if public_release_active() else rows

    async def get(self, identifier, source=None):
        kind, value = article_id(identifier)
        identity = kind, value
        source = source or (
            "pubmed" if kind in {"pmid", "doi"} else "europepmc"
        )
        if source == "pmc":
            if kind != "pmcid":
                raise ResearchError("invalid_identifier", "Use the article's PMC accession for PMC citation metadata.")
            uid = value[3:]
            data = await self.eutils("esummary", {"db": "pmc", "id": uid, "retmode": "json"})
            ids = collection(data, ("result", "uids"), element=str)
            row = data["result"].get(uid)
            if not ids:
                return {}
            if ids != [uid] or not isinstance(row, dict) or row.get("uid") != uid or row.get("error"):
                invalid_shape()
            identifiers = collection(row, ("articleids",))
            found = {}
            for entry in identifiers:
                key, item = entry.get("idtype"), entry.get("value")
                if key in {"pmcid", "pmid", "doi"}:
                    if not isinstance(item, str) or not item or key in found:
                        invalid_shape()
                    found[key] = item
            if found.get("pmcid") != value:
                raise ResearchError("identity_mismatch", "PMC did not confirm the requested article accession.")
            if any(
                row.get(field) is not None and not isinstance(row[field], str)
                for field in ("title", "fulljournalname", "source", "pubdate")
            ):
                invalid_shape()
            return {
                **found, "title": row.get("title"), "journal": row.get("fulljournalname") or row.get("source"),
                "publication_date_as_reported": row.get("pubdate"), "sources": ["pmc"],
                "url": f"https://pmc.ncbi.nlm.nih.gov/articles/{value}/",
            }
        if source == "pubmed":
            if kind != "pmid":
                result = await self.eutils(
                    "esearch",
                    {
                        "db": "pubmed",
                        "term": identifier_expression(identity, source),
                        "retmode": "json",
                        "retmax": 2,
                    },
                )
                ids = collection(result, ("esearchresult", "idlist"), element=str)
                if not ids:
                    return {}
                value = ",".join(ids)
            rows = self.parse_pubmed(
                await self.eutils("efetch", {"db": "pubmed", "id": value, "retmode": "xml"}, xml=True)
            )
            rows = qualified_articles(rows, identity)
            if len(rows) > 1:
                raise ResearchError("ambiguous_identifier", "Identifier resolved to multiple PubMed records.")
            return rows[0] if rows else {}
        if source != "europepmc":
            raise ResearchError("unsupported_source", "Article records support pubmed, europepmc or pmc.")
        data = await self.http.get(
            f"{EPMC}/search",
            params={"query": identifier_expression(identity, source), "format": "json", "resultType": "core", "pageSize": 2},
        )
        rows = qualified_articles([normalize_epmc(row) for row in collection(data, ("resultList", "result"))], identity)
        if len(rows) > 1:
            raise ResearchError("ambiguous_identifier", "Identifier resolved to multiple article records.")
        return rows[0] if rows else {}

    async def fulltext(self, identifier, view="text", start=1, end=100, limit=25, offset=0, *, source="europepmc"):
        if source not in {"europepmc", "pmc"}:
            raise ResearchError("unsupported_source", "Full text supports europepmc or pmc.")
        try:
            window = FulltextWindow(view="lines" if view == "text" else view, start=start, end=end)
        except ValidationError:
            raise invalid_parameters() from None
        start, end = window.start, window.end
        kind, value = article_id(identifier)
        if kind != "pmcid":
            article = await self.get(identifier, source="pubmed" if source == "pmc" else "europepmc")
            value = article.get("pmcid")
        if not value:
            raise ResearchError(
                "source_unavailable", "No PMC full-text accession is available for this article."
            )
        if not re.fullmatch(r"PMC[0-9]+", value):
            raise ResearchError("invalid_source_response", "Article metadata returned an invalid PMC accession.")
        if source == "pmc":
            root = await self.eutils("efetch", {"db": "pmc", "id": value[3:], "retmode": "xml"}, xml=True)
            articles = [root] if root.tag == "article" else root.findall("./article") if root.tag == "pmc-articleset" else []
            if len(articles) != 1:
                raise ResearchError("invalid_source_response", "PMC did not return exactly one article.")
            root = articles[0]
            accessions = {
                (node.text or "").strip().removeprefix("PMC")
                for node in root.findall("./front/article-meta/article-id")
                if node.get("pub-id-type") in {"pmc", "pmcid"}
            }
            if accessions != {value[3:]}:
                raise ResearchError("identity_mismatch", "PMC full text does not prove the requested accession.")
        else:
            root = await self.http.xml(f"{EPMC}/{segment(value)}/fullTextXML")
        if root.find("body") is None:
            raise ResearchError(
                "source_unavailable", "The retrieved record does not include article body text."
            )
        if view == "assets":
            assets = []
            for node in root.findall(".//supplementary-material"):
                for link in [node, *node.findall(".//media"), *node.findall(".//ext-link")]:
                    href = link.attrib.get("{http://www.w3.org/1999/xlink}href")
                    if href:
                        assets.append(
                            {
                                "id": node.attrib.get("id"),
                                "label": " ".join(node.itertext()).strip()[:300],
                                "href": href,
                                "retrieval": "metadata_only",
                                "source": source,
                                "pmcid": value,
                            }
                        )
            return {
                "pmcid": value,
                "assets": assets[offset : offset + limit],
                "total": len(assets),
                "rights": "Article-specific license and access conditions apply.",
            }
        lines = []
        outline = []

        def text_of(node):
            return " ".join(" ".join(node.itertext()).split())

        def append(text, *, heading=False):
            if text:
                if heading:
                    outline.append({"line": len(lines) + 1, "title": text})
                lines.append(text)

        def table(node):
            # JATS permits tables in a floats-group outside body. Preserve row
            # boundaries and spanning headers so subgroup columns stay distinct.
            label = node.find("label")
            caption = node.find("caption")
            append(" ".join(text_of(n) for n in (label, caption) if n is not None), heading=True)
            rows = node.findall(".//tr")
            for row in rows:
                cells = []
                for cell in row:
                    if cell.tag not in {"th", "td"}:
                        continue
                    spans = [f"{key}={cell.get(key)}" for key in ("rowspan", "colspan")
                             if cell.get(key) not in (None, "1")]
                    cells.append(text_of(cell) + (" [" + ", ".join(spans) + "]" if spans else ""))
                if cells:
                    append(" | ".join(cells))
            for foot in node.findall("table-wrap-foot"):
                append(text_of(foot))
            if not rows:
                append("Table body is not supplied as text in this XML.")

        def body(node):
            if node.tag == "table-wrap":
                table(node)
            elif node.tag in {"title", "p"}:
                append(text_of(node), heading=node.tag == "title")
            else:
                for child in node:
                    body(child)

        body(root.find("body"))
        for floating in root.findall("floats-group"):
            for node in floating.findall(".//table-wrap"):
                table(node)
        if view == "outline":
            return {"pmcid": value, "outline": outline, "line_count": len(lines)}
        return {
            "pmcid": value,
            "start": start,
            "end": min(end, len(lines)),
            "line_count": len(lines),
            "lines": [{"number": i + 1, "text": lines[i]} for i in range(start - 1, min(end, len(lines)))],
            "truncated": len(lines) > end,
            "license": (root.findtext(".//license-p") or "").strip(),
        }

    async def open_graph(self, identifier, relation, limit=10):
        from .open_citations import graph

        return await graph(self, identifier, relation, limit)



def focus_matches(row, focus):
    """Filter broad discovery suggestions without claiming biological causality."""
    phrase = r"\b" + r"\s+".join(re.escape(t) for t in focus.casefold().split()) + r"\b"
    title, abstract = str(row.get("title") or "").casefold(), str(row.get("abstract") or "").casefold()
    if re.search(phrase, title):
        return True
    mechanisms = r"\b(?:pathway|signaling|signalling|mechanism|caspase|regulat\w*|activat\w*|inhibit\w*)\b"
    return bool(re.search(phrase, abstract) and re.search(mechanisms, abstract))
