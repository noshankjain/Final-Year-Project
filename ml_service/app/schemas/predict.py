from pydantic import BaseModel
from typing import Dict, List, Optional


class ClinicalData(BaseModel):
    """
    Clinical/molecular features for the tabular branch.
    All fields except `age` are Optional to support Patient Mode,
    where missing biomarkers are predicted via neural + radiomics cross-modal imputation.
    """
    age: float
    tumor_size: Optional[float] = None
    lymph_nodes: Optional[int] = None
    er_status: Optional[int] = None
    pr_status: Optional[int] = None
    her2_status: Optional[int] = None
    grade: Optional[int] = None
    ki67: Optional[float] = None
    tp53_mutation: Optional[int] = None
    brca1_mutation: Optional[int] = None

    @property
    def is_complete(self) -> bool:
        return all(v is not None for v in [
            self.tumor_size, self.lymph_nodes, self.er_status,
            self.pr_status, self.her2_status, self.grade,
            self.ki67, self.tp53_mutation, self.brca1_mutation,
        ])

    @property
    def known_field_count(self) -> int:
        fields = [
            self.tumor_size, self.lymph_nodes, self.er_status,
            self.pr_status, self.her2_status, self.grade,
            self.ki67, self.tp53_mutation, self.brca1_mutation,
        ]
        return 1 + sum(1 for f in fields if f is not None)


class EstimatedClinicalData(BaseModel):
    values: Dict[str, float]
    confidence: Dict[str, float]
    method: str
    data_completeness_score: float


class AttentionWeights(BaseModel):
    image: float
    clinical: float
    patch_weights: List[float] = []


class PredictionResponse(BaseModel):
    # Core diagnosis & prognosis outputs
    diagnosis: str
    confidence: float
    confidence_lower: float
    confidence_upper: float
    prognosis_score: float       # 0-1 normalized mortality risk (higher = higher risk)
    survival_probability: float  # Calibrated 5-year survival probability S(60m) (higher = better)

    # XAI outputs
    gradcam_image_path: str
    shap_values: dict
    prognosis_shap_values: Optional[dict] = None
    attention_weights: Optional[AttentionWeights] = None
    xai_method: str = "Grad-CAM++ & SHAP"

    # Modality & MIL metadata
    image_modality: str = "histopathology"
    patch_count: int = 1
    processing_time_ms: float
    model_version: str
    demo_mode: bool

    # Patient-mode extras
    patient_mode: bool
    estimated_clinical_data: Optional[EstimatedClinicalData] = None
