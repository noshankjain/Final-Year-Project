import torch
import torch.nn as nn
from app.models.image_branch import ImageFeatureExtractor
from app.models.tabular_branch import TabularFeatureExtractor
from app.models.fusion import CrossAttentionFusion


class AuxClinicalHead(nn.Module):
    """
    Auxiliary neural predictor trained directly on image embeddings to estimate
    8 clinical/molecular biomarkers when only scan + age are available (Patient Mode).

    Output tensor layout (shape B, 8):
      [0] er_logit          (BCE binary)
      [1] pr_logit          (BCE binary)
      [2] her2_logit        (BCE binary)
      [3] grade_norm        (continuous ~0..1 -> grade 1..3)
      [4] tumor_size_z      (standardized z-score -> mm)
      [5] lymph_nodes_z     (standardized z-score -> count)
      [6] tp53_logit        (BCE binary)
      [7] brca1_logit       (BCE binary)
    """

    def __init__(self, image_dim: int = 512):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(image_dim, 128),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(128, 64),
            nn.ReLU(),
            nn.Linear(64, 8),
        )

    def forward(self, img_emb: torch.Tensor) -> torch.Tensor:
        return self.net(img_emb)


class MultiModalCancerModel(nn.Module):
    MODEL_VERSION = '2.0.0'

    def __init__(self, pretrained_backbone: bool = True):
        super().__init__()
        self.image_branch = ImageFeatureExtractor(pretrained=pretrained_backbone)
        self.tabular_branch = TabularFeatureExtractor()
        self.fusion = CrossAttentionFusion()

        # Task 1: Benign vs Malignant logits
        self.diagnosis_head = nn.Sequential(
            nn.Dropout(0.3),
            nn.Linear(128, 2),
        )

        # Task 2: Cox Proportional Hazards log-risk score (unbounded; higher = higher risk)
        # Residual clinical pathway ensures prognosis stays strongly grounded in clinical biomarkers
        self.prognosis_head = nn.Sequential(
            nn.Dropout(0.3),
            nn.Linear(256, 64),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(64, 1),
        )

        # Task 3: Neural cross-modal clinical biomarker estimator (Patient Mode)
        self.aux_clinical_head = AuxClinicalHead(image_dim=512)

    def forward(
        self,
        image_tensor: torch.Tensor,
        tabular_tensor: torch.Tensor,
        modality_id: torch.Tensor | None = None,
        has_image: torch.Tensor | None = None,
        has_tabular: torch.Tensor | None = None,
        return_details: bool = False,
    ):
        b = tabular_tensor.size(0)
        device = tabular_tensor.device

        if has_image is None:
            has_image = torch.ones(b, dtype=torch.bool, device=device)

        if has_image.all():
            img_emb, patch_weights = self.image_branch.forward_with_attention(image_tensor)
        elif has_image.any():
            # Compute ResNet50 + MIL ONLY on samples that actually carry images (saves CPU time)
            valid_emb, valid_pw = self.image_branch.forward_with_attention(image_tensor[has_image])
            img_emb = torch.zeros((b, 512), device=device, dtype=valid_emb.dtype)
            img_emb[has_image] = valid_emb
            k = valid_pw.size(1)
            patch_weights = torch.zeros((b, k), device=device, dtype=valid_pw.dtype)
            patch_weights[has_image] = valid_pw
            patch_weights[~has_image, 0] = 1.0
        else:
            img_emb = torch.zeros((b, 512), device=device, dtype=tabular_tensor.dtype)
            patch_weights = torch.ones((b, 1), device=device, dtype=tabular_tensor.dtype)

        tab_emb = self.tabular_branch(tabular_tensor)
        fused, modality_weights, tab_proj = self.fusion(
            img_emb,
            tab_emb,
            modality_id=modality_id,
            has_image=has_image,
            has_tabular=has_tabular,
            return_weights=True,
        )

        diagnosis_logits = self.diagnosis_head(fused)
        prog_input = torch.cat([fused, tab_proj], dim=-1)
        prognosis_log_risk = self.prognosis_head(prog_input)

        if not return_details:
            return diagnosis_logits, prognosis_log_risk

        aux_clinical = self.aux_clinical_head(img_emb)
        return {
            'diagnosis_logits': diagnosis_logits,
            'prognosis_log_risk': prognosis_log_risk,
            'aux_clinical': aux_clinical,
            'modality_weights': modality_weights,
            'patch_weights': patch_weights,
            'img_emb': img_emb,
            'fused_emb': fused,
        }

    def forward_from_embeddings(
        self,
        img_emb: torch.Tensor,
        tabular_tensor: torch.Tensor,
        modality_id: torch.Tensor | None = None,
        has_image: torch.Tensor | None = None,
        has_tabular: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Fast forward pass from pre-extracted image embedding (used by SHAP over clinical inputs)."""
        tab_emb = self.tabular_branch(tabular_tensor)
        fused, _, tab_proj = self.fusion(
            img_emb,
            tab_emb,
            modality_id=modality_id,
            has_image=has_image,
            has_tabular=has_tabular,
            return_weights=True,
        )
        diagnosis_logits = self.diagnosis_head(fused)
        prognosis_log_risk = self.prognosis_head(torch.cat([fused, tab_proj], dim=-1))
        return diagnosis_logits, prognosis_log_risk
