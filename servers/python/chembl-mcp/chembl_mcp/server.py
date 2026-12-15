"""ChEMBL MCP Server - Optimized Python Implementation.

Provides access to ChEMBL bioactive molecules database with composite tools.
"""

import re

from biomedmcp import transport as httpx
from typing import Optional, Literal, List
from fastmcp import FastMCP
from biomedmcp.errors import ResearchError, provider_boundary, provider_tool_boundary
from biomedmcp.native.shapes import collection, invalid_shape
from biomedmcp.public_release import active as public_release_active
from biomedmcp.public_release import selected_fields
from .properties import analyze_properties, number
from . import search

# Import ToolAnnotations for Anthropic compliance
try:
    from mcp.types import ToolAnnotations
    READ_ONLY_ANNOTATIONS = ToolAnnotations(
        title="Query ChEMBL",
        read_only_hint=True,
        open_world_hint=True,
    )
except ImportError:
    READ_ONLY_ANNOTATIONS = None

# Initialize server
mcp = FastMCP("chembl")

# Base URL for ChEMBL API
BASE_URL = "https://www.ebi.ac.uk/chembl/api/data"


async def chembl_api_request(
    endpoint: str,
    params: Optional[dict] = None,
    chembl_id: Optional[str] = None
) -> dict:
    """Make request to ChEMBL API with error handling."""
    if chembl_id:
        url = f"{BASE_URL}/{endpoint}/{chembl_id}.json"
    else:
        url = f"{BASE_URL}/{endpoint}.json"

    with provider_boundary("chembl"):
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url, params=params or {})
            response.raise_for_status()
            return response.json()


async def data_release():
    status = await chembl_api_request("status")
    version = status.get("chembl_db_version") if isinstance(status, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r"ChEMBL_[1-9]\d*", version, re.IGNORECASE):
        invalid_shape()
    return version


def reviewed_identity(row, version):
    identifier = row.get("molecule_chembl_id") if isinstance(row, dict) else None
    if not isinstance(identifier, str) or not re.fullmatch(r"CHEMBL[1-9]\d*", identifier):
        invalid_shape()
    projected = selected_fields(row, ("molecule_chembl_id", "pref_name", "molecule_type", "max_phase"))
    hierarchy = row.get("molecule_hierarchy")
    if isinstance(hierarchy, dict):
        projected["molecule_hierarchy"] = selected_fields(hierarchy, ("parent_chembl_id",))
    return {**projected, "source_release": version,
            "url": f"https://www.ebi.ac.uk/chembl/explore/compound/{identifier}"}


async def reviewed_search(operation, params):
    search.validate(operation, params)
    version = await data_release()
    if operation == "advanced_property_search":
        result = await search.property_page(chembl_api_request, reviewed_identity, version, params)
    else:
        await search.require_human_target(chembl_api_request, params["target_chembl_id"])
        if operation == "search_bioactivities":
            result = await search.activity_page(chembl_api_request, params)
        else:
            result = await search.compare_activities(chembl_api_request, params)
    if await data_release() != version:
        raise ResearchError("source_version_changed", "The ChEMBL data release changed during acquisition.", retryable=True)
    return {**result, "source_release": version, "url": "https://www.ebi.ac.uk/chembl/"}


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def search_compounds(
    query: str,
    search_type: Literal["name", "inchi", "similarity", "substructure"] = "name",
    smiles: Optional[str] = None,
    similarity_threshold: float = 0.7,
    limit: int = 25,
    offset: int = 0
) -> dict:
    """Search ChEMBL database for compounds by various methods.

    Args:
        query: Search query (compound name, synonym, identifier, or InChI string)
        search_type: Type of search to perform:
            - "name": Search by name or identifier (default)
            - "inchi": Search by InChI key or InChI string
            - "similarity": Find similar compounds by SMILES (requires smiles parameter)
            - "substructure": Find compounds containing substructure (requires smiles parameter)
        smiles: SMILES string (required for similarity and substructure searches)
        similarity_threshold: Similarity threshold for similarity search (0-1, default: 0.7)
        limit: Number of results to return (1-1000)
        offset: Number of results to skip

    Returns:
        Compound search results with structures and properties

    Examples:
        # Search for aspirin by name (verified via MCP)
        query="aspirin", search_type="name", limit=3

        # Search with small result set
        query="ibuprofen", limit=5

        # Search by InChI
        query="BSYNRYMUTXBXSQ-UHFFFAOYSA-N", search_type="inchi"
    """
    params = {"limit": min(limit, 1000), "offset": offset}

    if search_type == "name":
        params["q"] = query
        if public_release_active():
            version = await data_release()
            result = await chembl_api_request("molecule/search", params)
            if await data_release() != version:
                raise ResearchError("source_version_changed", "The ChEMBL data release changed during acquisition.", retryable=True)
            rows = collection(result, ("molecules",))
            page = result.get("page_meta")
            if not isinstance(page, dict) or type(total := page.get("total_count")) is not int or total < 0:
                invalid_shape()
            if page.get("offset") != offset or len(rows) != min(params["limit"], max(0, total - offset)):
                invalid_shape()
            return {"search_type": "name", "query": query, "source_release": version,
                    "total": total, "molecules": [reviewed_identity(row, version) for row in rows]}
        result = await chembl_api_request("molecule/search", params)
    elif search_type == "inchi":
        # InChI search using molecule search endpoint
        params["q"] = query
        result = await chembl_api_request("molecule/search", params)
    elif search_type == "similarity":
        if not smiles:
            return {"error": "SMILES parameter required for similarity search"}
        # Note: ChEMBL API similarity search requires different endpoint
        result = {"message": "Similarity search requires ChEMBL web services - use structure search instead", "query": query, "smiles": smiles}
    elif search_type == "substructure":
        if not smiles:
            return {"error": "SMILES parameter required for substructure search"}
        # Note: ChEMBL API substructure search requires different endpoint
        result = {"message": "Substructure search requires ChEMBL web services - use structure search instead", "query": query, "smiles": smiles}

    return {
        "search_type": search_type,
        "query": query,
        **result
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_compound_details(
    chembl_id: str,
    include_structure: bool = True,
    include_properties: bool = True,
    structure_format: Literal["smiles", "inchi", "all"] = "all"
) -> dict:
    """Get detailed information for a specific compound.

    Args:
        chembl_id: ChEMBL compound ID (e.g., CHEMBL59)
        include_structure: Include chemical structure data
        include_properties: Include molecular properties (MW, LogP, etc.)
        structure_format: Structure format to return

    Returns:
        Complete compound information including structure and properties

    Examples:
        # Get aspirin compound details
        "CHEMBL25"

        # Get ibuprofen details with all structure formats
        "CHEMBL521", structure_format="all"
    """
    if public_release_active():
        version = await data_release()
        result = await chembl_api_request("molecule", chembl_id=chembl_id)
        if await data_release() != version:
            raise ResearchError("source_version_changed", "The ChEMBL data release changed during acquisition.", retryable=True)
        projected = reviewed_identity(result, version)
        if projected["molecule_chembl_id"] != chembl_id.upper():
            invalid_shape()
        return projected
    result = await chembl_api_request("molecule", chembl_id=chembl_id)

    # Filter response based on parameters
    if not include_structure and "molecule_structures" in result:
        del result["molecule_structures"]

    if not include_properties and "molecule_properties" in result:
        del result["molecule_properties"]

    return result


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def search_targets(
    query: str,
    search_by: Literal["name", "uniprot", "type"] = "name",
    target_type: Optional[str] = None,
    organism: Optional[str] = None,
    limit: int = 25
) -> dict:
    """Search for biological targets in ChEMBL.

    Args:
        query: Target name, UniProt ID, or search query
        search_by: Search method:
            - "name": Search by target name (default)
            - "uniprot": Search by UniProt accession number
            - "type": Search by target type
        target_type: Filter by target type (e.g., "SINGLE PROTEIN", "PROTEIN COMPLEX")
        organism: Filter by organism (e.g., "Homo sapiens")
        limit: Number of results to return (1-1000)

    Returns:
        Target search results with target information

    Examples:
        # Search for EGFR targets
        "EGFR", limit=5

        # Search for kinase targets in humans
        "kinase", organism="Homo sapiens", limit=10

        # Find target by UniProt ID
        "P00533", search_by="uniprot"
    """
    params = {"q": query, "limit": min(limit, 1000)}

    if target_type:
        params["target_type"] = target_type

    if organism:
        params["organism"] = organism

    result = await chembl_api_request("target/search", params)

    return {
        "search_by": search_by,
        "query": query,
        **result
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_target_details(
    target_chembl_id: str,
    include_compounds: bool = False,
    include_pathways: bool = False,
    activity_type: Optional[str] = None,
    compound_limit: int = 25
) -> dict:
    """Get detailed information for a specific target.

    Args:
        target_chembl_id: ChEMBL target ID (e.g., CHEMBL2095173)
        include_compounds: Include compounds tested against this target
        include_pathways: Include biological pathways (if available)
        activity_type: Filter compounds by activity type (e.g., "IC50", "Ki", "Kd")
        compound_limit: Maximum compounds to return if include_compounds=True

    Returns:
        Complete target information and optionally associated compounds

    Examples:
        # Get target information
        get_target_details("CHEMBL2095173")

        # Get target with active compounds
        get_target_details("CHEMBL2095173", include_compounds=True, activity_type="IC50")
    """
    result = await chembl_api_request("target", chembl_id=target_chembl_id)

    # Optionally fetch compounds for this target
    if include_compounds:
        params = {"target_chembl_id": target_chembl_id, "limit": compound_limit}
        if activity_type:
            params["standard_type"] = activity_type

        try:
            activities = await chembl_api_request("activity", params)
            result["associated_compounds"] = activities
        except Exception as e:
            result["associated_compounds"] = {"error": str(e)}

    return result


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
@provider_tool_boundary("chembl")
async def search_bioactivities(
    target_chembl_id: Optional[str] = None,
    molecule_chembl_id: Optional[str] = None,
    assay_chembl_id: Optional[str] = None,
    activity_type: Optional[str] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    units: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Search bioactivity measurements and assay results.

    Args:
        target_chembl_id: Filter by ChEMBL target ID
        molecule_chembl_id: Filter by ChEMBL compound ID
        assay_chembl_id: Filter by ChEMBL assay ID
        activity_type: Activity type (e.g., "IC50", "Ki", "EC50", "Kd")
        min_value: Minimum activity value
        max_value: Maximum activity value
        units: Units filter (e.g., "nM", "uM")
        limit: Number of results to return (1-1000)

    Returns:
        Bioactivity measurements matching the search criteria

    Examples:
        # Get activities for a target
        search_bioactivities(target_chembl_id="CHEMBL2095173", activity_type="IC50")

        # Get activities for a compound
        search_bioactivities(molecule_chembl_id="CHEMBL59", limit=50)

        # Find activities in specific range
        search_bioactivities(activity_type="IC50", min_value=1, max_value=100, units="nM")
    """
    if public_release_active():
        return await reviewed_search("search_bioactivities", locals())
    search.bounds(locals(), "min_value", "max_value")
    params = {"limit": min(limit, 1000), "offset": offset}

    if target_chembl_id:
        params["target_chembl_id"] = target_chembl_id
    if molecule_chembl_id:
        params["molecule_chembl_id"] = molecule_chembl_id
    if assay_chembl_id:
        params["assay_chembl_id"] = assay_chembl_id
    if activity_type:
        params["standard_type"] = activity_type
    if units:
        params["standard_units"] = units
    if min_value is not None:
        params["standard_value__gte"] = min_value
    if max_value is not None:
        params["standard_value__lte"] = max_value

    result = await chembl_api_request("activity", params)

    return {
        "filters": {
            "target": target_chembl_id,
            "molecule": molecule_chembl_id,
            "assay": assay_chembl_id,
            "type": activity_type,
            "value_range": f"{min_value}-{max_value}" if min_value is not None and max_value is not None else None
        },
        **result
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_assay_details(
    assay_chembl_id: str,
    include_activities: bool = False,
    activity_limit: int = 25
) -> dict:
    """Get detailed information for a specific assay.

    Args:
        assay_chembl_id: ChEMBL assay ID (e.g., CHEMBL1217643)
        include_activities: Include bioactivity measurements from this assay
        activity_limit: Maximum activities to return if include_activities=True

    Returns:
        Complete assay information and optionally bioactivity measurements

    Examples:
        # Get assay information
        get_assay_details("CHEMBL1217643")

        # Get assay with activity data
        get_assay_details("CHEMBL1217643", include_activities=True, activity_limit=50)
    """
    if public_release_active():
        from biomedmcp.public_release import gated

        if include_activities or not re.fullmatch(r"CHEMBL[1-9]\d*", assay_chembl_id):
            raise gated("chembl", message="Hosted assay lookup serves metadata for one exact human assay.")
        version = await data_release()
        result = await chembl_api_request("assay", chembl_id=assay_chembl_id)
        if not isinstance(result, dict) or result.get("assay_chembl_id") != assay_chembl_id:
            invalid_shape()
        if result.get("assay_tax_id") != 9606 or result.get("assay_organism") != "Homo sapiens":
            raise gated("chembl", message="The provider did not identify this as a human assay.")
        if await data_release() != version:
            raise ResearchError("source_version_changed", "The ChEMBL data release changed during acquisition.", retryable=True)
        for field in ("target_chembl_id", "document_chembl_id"):
            value = result.get(field)
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"CHEMBL[1-9]\d*", value)):
                invalid_shape()
        if not isinstance(result.get("assay_type"), str) or not re.fullmatch(r"[A-Z]", result["assay_type"]):
            invalid_shape()
        return {
            **selected_fields(result, ("assay_chembl_id", "assay_type", "assay_organism", "assay_tax_id",
                                       "target_chembl_id", "document_chembl_id")),
            "source_release": version, "url": f"https://www.ebi.ac.uk/chembl/explore/assay/{assay_chembl_id}",
        }
    result = await chembl_api_request("assay", chembl_id=assay_chembl_id)

    # Optionally fetch activities for this assay
    if include_activities:
        try:
            activities = await chembl_api_request(
                "activity",
                params={"assay_chembl_id": assay_chembl_id, "limit": activity_limit}
            )
            result["activities"] = activities
        except Exception as e:
            result["activities"] = {"error": str(e)}

    return result


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
@provider_tool_boundary("chembl")
async def compare_compound_activities(
    molecule_chembl_ids: List[str],
    target_chembl_id: Optional[str] = None,
    activity_type: Optional[str] = None
) -> dict:
    """Compare bioactivity data across multiple compounds.

    Args:
        molecule_chembl_ids: List of ChEMBL compound IDs to compare (2-10 compounds)
        target_chembl_id: Optional target filter for comparison
        activity_type: Optional activity type for comparison (e.g., "IC50", "Ki")

    Returns:
        Comparative bioactivity data for the specified compounds

    Examples:
        # Compare IC50 values for compounds against a target
        compare_compound_activities(
        ...     ["CHEMBL59", "CHEMBL25"],
        ...     target_chembl_id="CHEMBL2095173",
        ...     activity_type="IC50"
        ... )

        # Compare general activities
        compare_compound_activities(["CHEMBL59", "CHEMBL25", "CHEMBL192"])
    """
    if public_release_active():
        return await reviewed_search("compare_compound_activities", locals())
    if len(molecule_chembl_ids) < 2 or len(molecule_chembl_ids) > 10:
        return {"error": "Please provide between 2 and 10 compound IDs"}

    results = {}
    for chembl_id in molecule_chembl_ids:
        params = {"molecule_chembl_id": chembl_id, "limit": 100}
        if target_chembl_id:
            params["target_chembl_id"] = target_chembl_id
        if activity_type:
            params["standard_type"] = activity_type

        try:
            activities = await chembl_api_request("activity", params)
            results[chembl_id] = activities
        except Exception as e:
            results[chembl_id] = {"error": str(e)}

    return {
        "comparison_type": "bioactivity",
        "compounds": molecule_chembl_ids,
        "target_filter": target_chembl_id,
        "activity_type_filter": activity_type,
        "results": results
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def search_drugs(
    query: str,
    search_type: Literal["name", "indication", "mechanism"] = "name",
    development_phase: Optional[str] = None,
    therapeutic_area: Optional[str] = None,
    drug_type: Optional[str] = None,
    limit: int = 25
) -> dict:
    """Search for approved drugs and clinical candidates.

    Args:
        query: Drug name, indication, or mechanism search query
        search_type: Type of search:
            - "name": Search by drug name (default)
            - "indication": Search by therapeutic indication/disease
            - "mechanism": Search by mechanism of action
        development_phase: Filter by phase (e.g., "Approved", "Phase III", "Phase II")
        therapeutic_area: Filter by therapeutic area
        drug_type: Filter by drug type (e.g., "Small molecule", "Antibody")
        limit: Number of results to return (1-1000)

    Returns:
        Drug information including development status and indications

    Examples:
        # Search approved drugs
        search_drugs("aspirin", development_phase="Approved")

        # Search by indication
        search_drugs("diabetes", search_type="indication")

        # Find antibody drugs
        search_drugs("cancer", drug_type="Antibody")
    """
    params = {"q": query, "limit": min(limit, 1000)}

    # Use molecule endpoint with filters
    result = await chembl_api_request("molecule/search", params)

    return {
        "search_type": search_type,
        "query": query,
        "development_phase": development_phase,
        "therapeutic_area": therapeutic_area,
        **result
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_drug_details(
    chembl_id: str,
    include_mechanism: bool = True,
    include_indications: bool = True,
    include_trials: bool = False
) -> dict:
    """Get drug development status and detailed information.

    Args:
        chembl_id: ChEMBL compound ID
        include_mechanism: Include mechanism of action data
        include_indications: Include therapeutic indications
        include_trials: Include clinical trial information (if available)

    Returns:
        Drug development information with mechanism and indications

    Examples:
        # Get full drug information
        get_drug_details("CHEMBL59", include_mechanism=True, include_indications=True)

        # Get basic drug info only
        get_drug_details("CHEMBL25", include_mechanism=False, include_indications=False)
    """
    result = await chembl_api_request("molecule", chembl_id=chembl_id)

    # Optionally fetch mechanism of action
    if include_mechanism:
        try:
            mechanism = await chembl_api_request(
                "mechanism",
                params={"molecule_chembl_id": chembl_id}
            )
            result["mechanism_of_action"] = mechanism
        except Exception as e:
            result["mechanism_of_action"] = {"error": str(e)}

    # Optionally fetch drug indications
    if include_indications:
        try:
            indications = await chembl_api_request(
                "drug_indication",
                params={"molecule_chembl_id": chembl_id}
            )
            result["indications"] = indications
        except Exception as e:
            result["indications"] = {"error": str(e)}

    return result


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def analyze_compound_properties(
    chembl_id: Optional[str] = None,
    smiles: Optional[str] = None,
    property_type: Literal["all", "drug_likeness", "admet", "descriptors"] = "all"
) -> dict:
    """Read ChEMBL physicochemical descriptors and compute bounded rule-of-five checks.

    Args:
        chembl_id: ChEMBL compound ID (provide either chembl_id or smiles)
        smiles: SMILES string (alternative to chembl_id)
        property_type: Type of properties to analyze:
            - "all": Available physicochemical descriptors and rule-of-five checks
            - "drug_likeness": Lipinski Rule of Five and drug-likeness metrics
            - "admet": Reports unavailable: this acquisition supplies no ADMET measurements
            - "descriptors": Molecular descriptors and physicochemical properties

    Returns:
        Raw provider assertions plus descriptor coverage, units and calculated threshold checks.
        Missing inputs prevent a complete assessment; no efficacy or clinical suitability is inferred.
        Direct SMILES calculation is unavailable; supply a ChEMBL record ID for measured descriptors.

    Examples:
        # Check aspirin drug-likeness
        chembl_id="CHEMBL25", property_type="drug_likeness"

        # Analyze all properties for a compound
        chembl_id="CHEMBL59", property_type="all"

        # Get descriptors
        chembl_id="CHEMBL521", property_type="descriptors"
    """
    if public_release_active():
        from biomedmcp.public_release import gated

        if (not chembl_id or not re.fullmatch(r"CHEMBL[1-9]\d*", chembl_id)
                or smiles is not None or property_type not in {"all", "descriptors", "drug_likeness"}):
            raise gated("chembl", message="Hosted compound analysis serves descriptors for one exact ChEMBL accession.")
        version = await data_release()
        compound = await chembl_api_request("molecule", chembl_id=chembl_id)
        if await data_release() != version:
            raise ResearchError("source_version_changed", "The ChEMBL data release changed during acquisition.", retryable=True)
        identity = reviewed_identity(compound, version)
        with provider_boundary("chembl"):
            raw = compound.get("molecule_properties")
            if raw is not None and not isinstance(raw, dict):
                invalid_shape()
            raw = raw or {}
            measurements = {
                field: number(raw.get(field), integer=integer, minimum=minimum, maximum=maximum)
                for field, integer, minimum, maximum in (
                    ("full_mwt", False, 0, None), ("alogp", False, None, None),
                    ("hbd", True, 0, None), ("hba", True, 0, None), ("num_ro5_violations", True, 0, 4),
                )
            }
            descriptors = {key: value for key, value in measurements.items() if value is not None}
            if descriptors.get("full_mwt") == 0:
                invalid_shape()
            result = analyze_properties({**identity, "molecule_properties": descriptors}, chembl_id, property_type)
        return {key: value for key, value in {**result, **identity}.items() if key != "compound_info"}
    if not chembl_id and not smiles:
        return {"error": "Please provide either chembl_id or smiles parameter"}

    if chembl_id:
        compound_data = await chembl_api_request("molecule", chembl_id=chembl_id)
        with provider_boundary("chembl"):
            return analyze_properties(compound_data, chembl_id, property_type)
    return {
        "smiles": smiles,
        "section_outcomes": {"properties": "unavailable"},
        "warnings": ["Property calculation from SMILES is unavailable; no descriptors were measured or computed."],
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def batch_compound_lookup(
    chembl_ids: List[str],
    include_structures: bool = False,
    include_properties: bool = True
) -> dict:
    """Retrieve information for multiple compounds efficiently.

    Args:
        chembl_ids: List of ChEMBL compound IDs (1-50 compounds)
        include_structures: Include chemical structure data
        include_properties: Include molecular properties

    Returns:
        Batch results for all requested compounds

    Examples:
        # Lookup aspirin and ibuprofen
        ["CHEMBL25", "CHEMBL521"], include_properties=True

        # Batch lookup with structures
        >>> await batch_compound_lookup(
        ...     ["CHEMBL59", "CHEMBL25", "CHEMBL192"],
        ...     include_structures=True
        ... )
    """
    if len(chembl_ids) < 1 or len(chembl_ids) > 50:
        return {"error": "Please provide between 1 and 50 compound IDs"}

    results = []
    for chembl_id in chembl_ids:
        try:
            compound = await chembl_api_request("molecule", chembl_id=chembl_id)

            # Filter based on parameters
            if not include_structures and "molecule_structures" in compound:
                del compound["molecule_structures"]
            if not include_properties and "molecule_properties" in compound:
                del compound["molecule_properties"]

            results.append({"chembl_id": chembl_id, "data": compound, "success": True})
        except Exception as e:
            results.append({"chembl_id": chembl_id, "error": str(e), "success": False})

    return {
        "total_requested": len(chembl_ids),
        "total_successful": sum(1 for r in results if r["success"]),
        "results": results
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_cross_references(
    chembl_id: str,
    reference_type: Literal["all", "compound", "target"] = "all"
) -> dict:
    """Get links to external databases (PubChem, DrugBank, PDB, UniProt, etc.).

    Args:
        chembl_id: ChEMBL compound or target ID
        reference_type: Type of cross-references to retrieve

    Returns:
        External database identifiers and links

    Examples:
        # Get all external references for a compound
        get_cross_references("CHEMBL59", reference_type="compound")

        # Get target cross-references
        get_cross_references("CHEMBL2095173", reference_type="target")
    """
    # Determine if compound or target
    if chembl_id.startswith("CHEMBL") and reference_type in ["all", "compound"]:
        try:
            result = await chembl_api_request("molecule", chembl_id=chembl_id)

            xrefs = {}
            if "molecule_structures" in result and result["molecule_structures"]:
                structures = result["molecule_structures"]
                xrefs["inchi_key"] = structures.get("standard_inchi_key")
                xrefs["smiles"] = structures.get("canonical_smiles")

            # Extract cross-references from result
            return {
                "chembl_id": chembl_id,
                "type": "compound",
                "cross_references": xrefs,
                "full_data": result
            }
        except Exception as e:
            return {"error": str(e)}

    # Try as target
    if reference_type in ["all", "target"]:
        try:
            result = await chembl_api_request("target", chembl_id=chembl_id)
            return {
                "chembl_id": chembl_id,
                "type": "target",
                "cross_references": result.get("target_components", []),
                "full_data": result
            }
        except Exception as e:
            return {"error": str(e)}

    return {"error": "Invalid ChEMBL ID or reference type"}


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
@provider_tool_boundary("chembl")
async def advanced_property_search(
    min_mw: Optional[float] = None,
    max_mw: Optional[float] = None,
    min_logp: Optional[float] = None,
    max_logp: Optional[float] = None,
    max_hbd: Optional[int] = None,
    max_hba: Optional[int] = None,
    ro5_compliant: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Search compounds using multiple chemical and biological property filters.

    Args:
        min_mw: Minimum molecular weight (Da)
        max_mw: Maximum molecular weight (Da)
        min_logp: Minimum LogP value
        max_logp: Maximum LogP value
        max_hbd: Maximum hydrogen bond donors
        max_hba: Maximum hydrogen bond acceptors
        ro5_compliant: Keep compounds with at most one reported Rule of Five violation
        limit: Number of results to return (1-25)
        offset: Position from the previous provider window

    Returns:
        Compounds matching the specified property criteria

    Examples:
        # Find drug-like molecules
        advanced_property_search(
        ...     min_mw=200, max_mw=500,
        ...     max_logp=5, max_hbd=5, max_hba=10,
        ...     ro5_compliant=True
        ... )

        # Find small molecules
        advanced_property_search(min_mw=100, max_mw=300, limit=25)
    """
    return await reviewed_search("advanced_property_search", locals())
