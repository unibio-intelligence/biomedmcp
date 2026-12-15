"""Registry assertions preserve their source coding and enrollment meaning."""

import json
import re
from functools import cache
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .errors import ResearchError

TRIAL_RESULTS_GUIDANCE = (
    "has_results is the registry posting flag: true means posted, false means not posted, "
    "and null means unknown. This profile provides registry metadata. Follow the study URL for outcome tables."
)


def trial_identifier(value):
    value = value.strip()
    nct = r"NCT[0-9]{8}"
    match = re.fullmatch(nct, value, re.IGNORECASE)
    if match and value.upper() != "NCT00000000":
        return value.upper()
    match = re.fullmatch(
        rf"https://clinicaltrials\.gov/study/({nct})/?(?:\?[^#\s]*)?(?:#[^\s]*)?", value, re.IGNORECASE
    )
    if match and len(re.findall(nct, value, re.IGNORECASE)) == 1 and match[1].upper() != "NCT00000000":
        return match[1].upper()
    raise ResearchError(
        "invalid_identifier", "Expected one ClinicalTrials.gov study identifier.",
        correction="Use NCT06274346 or https://clinicaltrials.gov/study/NCT06274346.",
        details=[{"path": "$.id", "constraint": "one_nct_id_or_canonical_study_url"}],
    )


def study_url(nct_id):
    return f"https://clinicaltrials.gov/study/{nct_id}"


def trial_lookup(nct_id):
    return {"tool": "get_record", "arguments": {"entity": "trial", "id": nct_id, "sections": ["record"]}}


def restricted_trial_results(nct_id):
    return {"status": "unavailable", "reason": "operation_not_enabled", "url": study_url(nct_id)}


def trial_links(nct_id):
    from .public_release import active

    return {
        "url": study_url(nct_id), "nct_id": nct_id, "lookup_action": trial_lookup(nct_id),
        **({"results_availability": restricted_trial_results(nct_id)} if active() else {}),
    }


@cache
def registry_countries():
    values = json.loads(files("biomedmcp").joinpath("trial-countries.json").read_text())
    return {" ".join(name.split()).casefold(): name.strip() for name in values["names"]}


COUNTRY_ALIASES = {
    "us": "United States", "usa": "United States", "u.s.": "United States", "u.s.a.": "United States",
    "united states of america": "United States", "ca": "Canada", "can": "Canada",
    "uk": "United Kingdom", "gb": "United Kingdom", "gbr": "United Kingdom",
    "au": "Australia", "aus": "Australia", "fr": "France", "fra": "France",
    "de": "Germany", "deu": "Germany", "jp": "Japan", "jpn": "Japan",
}


def country_name(value):
    key = " ".join(value.split()).casefold()
    return COUNTRY_ALIASES.get(key) or registry_countries().get(key)


def normalize_trial_filters(filters, source):
    from clinical_trials_mcp.contracts import PHASE_COMBINATIONS, PHASES, STATUSES

    if source == "nci":
        if filters.get("country"):
            raise ResearchError(
                "unsupported_filter", "Country filtering requires source=clinical-trials.",
                correction="Set filters.source to clinical-trials and use the registry's country name.",
            )
        return filters
    normalized = dict(filters)
    for field, allowed, normalize in (
        ("phase", PHASES | PHASE_COMBINATIONS.keys(), lambda value: re.sub(r"(?<=PHASE)_+(?=[1-4](?:_|$))", "", value)),
        ("status", STATUSES, lambda value: value),
    ):
        if field not in filters:
            continue
        value = normalize(re.sub(r"[\s,/-]+", "_", filters[field].strip().upper()))
        if field == "phase" and re.fullmatch(r"PHASE[12]_[23]", value):
            value = value[:-1] + "PHASE" + value[-1]
        if value not in allowed:
            raise ResearchError(
                "invalid_parameters", f"Unknown ClinicalTrials.gov {field}.",
                correction=f"Use one of: {', '.join(sorted(allowed))}.",
                details=[{"path": f"$.filters.{field}", "constraint": "enum"}],
            )
        normalized[field] = value
    if "country" in filters:
        normalized["country"] = country_name(filters["country"])
        if not normalized["country"]:
            raise ResearchError(
                "invalid_parameters", "Unknown ClinicalTrials.gov country.",
                correction="Use a registry country name or a supported alias such as US, USA, CA, or UK.",
                details=[{"path": "$.filters.country", "constraint": "registry_country"}],
            )
    return normalized


def has_trial_country(row, country):
    protocol = module(row, "protocolSection")
    locations = module(protocol, "contactsLocationsModule").get("locations", [])
    if not isinstance(locations, list):
        invalid_trial()
    matches = []
    for location in locations:
        if not isinstance(location, dict):
            invalid_trial()
        name = location.get("country")
        if name is not None and not isinstance(name, str):
            invalid_trial()
        if name:
            matches.append(country_name(name))
    return country in matches


class TrialIdentity(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"namespace": {"const": "nct"}}},
                    "then": {
                        "properties": {"value": {"pattern": r"^NCT\d{8}$", "not": {"const": "NCT00000000"}}}
                    },
                    "else": {"properties": {"value": {"pattern": r"^NCI-\d{4}-\d{5,}$"}}},
                }
            ]
        },
    )
    namespace: Literal["nct", "nci"]
    value: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def identity(self):
        pattern = r"NCT\d{8}" if self.namespace == "nct" else r"NCI-\d{4}-\d{5,}"
        if not re.fullmatch(pattern, self.value) or self.value == "NCT00000000":
            raise ValueError("Invalid trial registry identity")
        return self


class TrialEnrollment(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"count": {"type": "null"}}},
                    "then": {"properties": {"missingness": {"const": "not_supplied"}}},
                    "else": {"properties": {"missingness": {"const": "reported"}}},
                }
            ]
        },
    )
    count: int | None = Field(ge=0)
    basis: Literal["actual", "estimated", "minimum_target", "not_supplied"]
    unit: Literal["participants"] = "participants"
    missingness: Literal["reported", "not_supplied"]
    role: Literal["registry_enrollment", "minimum_target_accrual"]

    @model_validator(mode="after")
    def supplied(self):
        if (self.count is None) != (self.missingness == "not_supplied"):
            raise ValueError("Enrollment missingness must match its supplied count")
        return self


class TrialRecord(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)
    record_type: Literal["trial"] = "trial"
    assertion_type: Literal["registry_record"] = "registry_record"
    source: Literal["clinical-trials", "nci"]
    identities: list[TrialIdentity] = Field(min_length=1, max_length=64)
    species: Literal[9606] = 9606
    title: str | None
    status: str | None
    phases: list[str] | None
    study_type: str | None
    enrollment: TrialEnrollment
    has_results: bool | None
    results_missingness: Literal["reported", "not_supplied", "not_normalized"]
    nct_id: str | None = Field(default=None, pattern=r"^NCT[0-9]{8}$")
    lookup_action: dict | None = None
    results_availability: dict | None = None
    source_release: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)


def invalid_trial():
    raise ResearchError(
        "invalid_source_response", "Provider trial metadata violates its scientific record contract."
    )


def module(row, key):
    value = row.get(key, {})
    if not isinstance(value, dict):
        invalid_trial()
    return value


def trial_record(row, source):
    if not isinstance(row, dict):
        invalid_trial()
    if source == "clinical-trials":
        from clinical_trials_mcp.contracts import CONTRACT, PHASES, STATUSES

        protocol = module(row, "protocolSection")
        identity = module(protocol, "identificationModule")
        design = module(protocol, "designModule")
        enrollment = module(design, "enrollmentInfo")
        count = enrollment.get("count")
        basis = enrollment.get("type")
        if basis is not None and (not isinstance(basis, str) or basis not in {"ACTUAL", "ESTIMATED"}):
            invalid_trial()
        status = module(protocol, "statusModule").get("overallStatus")
        phases = design.get("phases")
        study_type = design.get("studyType")
        if study_type is not None and (
            not isinstance(study_type, str)
            or study_type not in CONTRACT["components"]["schemas"]["StudyType"]["enum"]
        ):
            invalid_trial()
        if status is not None and (not isinstance(status, str) or status not in STATUSES):
            invalid_trial()
        if phases is not None and (
            not isinstance(phases, list) or any(not isinstance(p, str) or p not in PHASES for p in phases)
        ):
            invalid_trial()
        aliases = identity.get("nctIdAliases", [])
        if not isinstance(aliases, list):
            invalid_trial()
        ids = [{"namespace": "nct", "value": value} for value in [identity.get("nctId"), *aliases]]
        values = {
            **trial_links(identity.get("nctId")),
            "title": identity.get("briefTitle"),
            "status": status,
            "phases": phases,
            "study_type": study_type,
            "enrollment": {
                "count": count,
                "basis": {"ACTUAL": "actual", "ESTIMATED": "estimated", None: "not_supplied"}[basis],
                "role": "registry_enrollment",
                "missingness": "not_supplied" if count is None else "reported",
            },
            "has_results": row.get("hasResults"),
            "results_missingness": "not_supplied" if row.get("hasResults") is None else "reported",
        }
    elif source == "nci":
        phase = row.get("phase")
        if phase is not None and not isinstance(phase, dict):
            invalid_trial()
        label = phase.get("phase") if phase is not None else None
        ids = [{"namespace": "nci", "value": row.get("nci_id")}]
        if row.get("nct_id") is not None:
            ids.append({"namespace": "nct", "value": row["nct_id"]})
        count = row.get("minimum_target_accrual_number")
        values = {
            "title": row.get("brief_title"),
            "status": row.get("current_trial_status"),
            "phases": [label] if label is not None else None,
            "study_type": row.get("study_protocol_type"),
            "enrollment": {
                "count": count,
                "basis": "minimum_target" if count is not None else "not_supplied",
                "role": "minimum_target_accrual",
                "missingness": "not_supplied" if count is None else "reported",
            },
            # The selected NCI fixture does not establish results_posted's full
            # contract or its equivalence to ClinicalTrials.gov's HasResults.
            "has_results": None,
            "results_missingness": "not_normalized",
        }
    else:
        invalid_trial()
    try:
        return TrialRecord.model_validate(
            {
                **row,
                **values,
                "record_type": "trial",
                "assertion_type": "registry_record",
                "source": source,
                "identities": ids,
                "species": 9606,
                "source_release": row.get("clinical_trials_data_timestamp") if source == "clinical-trials" else None,
                "evidence_ids": [],
            }
        ).model_dump(mode="json")
    except ValidationError:
        invalid_trial()


def rank_trials(rows, query):
    """Prioritize direct title/condition mentions within acquired source windows."""
    import re

    tokens = set(re.findall(r"\w+", query.casefold()))
    ranked = []
    for index, record in enumerate(rows):
        row = dict(record)
        conditions = row.get("conditions") or row.get("protocolSection", {}).get("conditionsModule", {}).get(
            "conditions", []
        )
        conditions = [c for c in conditions if isinstance(c, str)] if isinstance(conditions, list) else []
        title = str(row.get("title") or "").casefold()
        condition_words = set(re.findall(r"\w+", " ".join(conditions).casefold()))
        title_words = set(re.findall(r"\w+", title))
        # Registry titles commonly use regular plural disease names. Match
        # those whole words without making substrings into disease identities.
        title_matches = {t for t in tokens if t in title_words or t + "s" in title_words}
        condition_matches = {t for t in tokens if t in condition_words or t + "s" in condition_words}
        exact_condition = any(set(re.findall(r"\w+", c.casefold())) == tokens for c in conditions)
        score = 2 * len(title_matches) + len(condition_matches) + 2 * exact_condition
        row["conditions"] = conditions
        row["ranking"] = {
            "method": "title_condition_overlap",
            "score": score,
            "title_matches": len(title_matches),
            "condition_matches": len(condition_matches),
            "exact_condition": exact_condition,
            "scope": "Fetched provider windows; subtype matches remain eligible.",
        }
        ranked.append((score, index, row))
    return [row for _, _, row in sorted(ranked, key=lambda item: (-item[0], item[1]))]
