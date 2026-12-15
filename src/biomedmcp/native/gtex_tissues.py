"""Canonical tissue identifiers shared by the GTEx v8 and v10 catalogs."""

from ..errors import ResearchError

# Dataset tissueSiteDetail reports for v8 and v10, checked 2026-12-11.
TISSUES = [
    "Adipose_Subcutaneous",
    "Adipose_Visceral_Omentum",
    "Adrenal_Gland",
    "Artery_Aorta",
    "Artery_Coronary",
    "Artery_Tibial",
    "Bladder",
    "Brain_Amygdala",
    "Brain_Anterior_cingulate_cortex_BA24",
    "Brain_Caudate_basal_ganglia",
    "Brain_Cerebellar_Hemisphere",
    "Brain_Cerebellum",
    "Brain_Cortex",
    "Brain_Frontal_Cortex_BA9",
    "Brain_Hippocampus",
    "Brain_Hypothalamus",
    "Brain_Nucleus_accumbens_basal_ganglia",
    "Brain_Putamen_basal_ganglia",
    "Brain_Spinal_cord_cervical_c-1",
    "Brain_Substantia_nigra",
    "Breast_Mammary_Tissue",
    "Cells_Cultured_fibroblasts",
    "Cells_EBV-transformed_lymphocytes",
    "Cervix_Ectocervix",
    "Cervix_Endocervix",
    "Colon_Sigmoid",
    "Colon_Transverse",
    "Esophagus_Gastroesophageal_Junction",
    "Esophagus_Mucosa",
    "Esophagus_Muscularis",
    "Fallopian_Tube",
    "Heart_Atrial_Appendage",
    "Heart_Left_Ventricle",
    "Kidney_Cortex",
    "Kidney_Medulla",
    "Liver",
    "Lung",
    "Minor_Salivary_Gland",
    "Muscle_Skeletal",
    "Nerve_Tibial",
    "Ovary",
    "Pancreas",
    "Pituitary",
    "Prostate",
    "Skin_Not_Sun_Exposed_Suprapubic",
    "Skin_Sun_Exposed_Lower_leg",
    "Small_Intestine_Terminal_Ileum",
    "Spleen",
    "Stomach",
    "Testis",
    "Thyroid",
    "Uterus",
    "Vagina",
    "Whole_Blood",
]


def key(value):
    """Fold an identifier or portal display name, e.g. `Skin - Sun Exposed (Lower leg)`."""
    words = value.replace("_", " ").replace("(", " ").replace(")", " ").casefold().split()
    return " ".join(word for word in words if word != "-")


TISSUE_IDS = {key(value): value for value in TISSUES}


def tissue_id(value, section="expression"):
    found = TISSUE_IDS.get(key(value))
    if found is None:
        raise ResearchError(
            "invalid_tissue_id",
            "GTEx does not list this tissue for the selected dataset.",
            correction="Call query_source with source=gtex, operation=get_metadata and params.info_type=tissues. "
            "Use a returned tissueSiteDetailId such as Whole_Blood.",
            details=[
                {"path": f"$.section_parameters.{section}.tissue_id", "constraint": "gtex_tissue_catalog"}
            ],
        )
    return found
