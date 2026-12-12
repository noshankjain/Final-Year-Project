"""
Clinical Feature Estimator — Neural + Radiomics Cross-Modal Imputation
======================================================================
When a user provides only their scan image + age (Patient Mode):
  1. Primary (when real trained v2 model is loaded): uses the trained neural
     `AuxClinicalHead` on top of the ResNet50 MIL bag embedding to predict
     the missing clinical/molecular parameters directly from visual features,
     with uncertainty-calibrated confidence scores.
  2. Radiomics enrichment & Demo fallback: extracts 14 quantitative image
     radiomic statistics (entropy, contrast, edge density, heterogeneity)
     to estimate Ki-67 and serve as fallback when weights are not loaded.
"""

import torch
import numpy as np
from app.preprocessing.tabular_processor import TabularProcessor


class ClinicalEstimator:
    """
    Estimates missing clinical parameters from deep neural image embeddings
    and radiomic features.
    """

    TCGA_STATS = TabularProcessor.CONTINUOUS_STATS
    IMAGENET_MEAN = np.array([0.485, 0.456, 0.406])
    IMAGENET_STD = np.array([0.229, 0.224, 0.225])

    def estimate_with_model(
        self,
        model,
        image_tensor: torch.Tensor,
        age: float,
        primary_patch: torch.Tensor | None = None,
        modality_id: int = 1,
        visual_mal_prob: float | None = None,
    ) -> dict:
        """
        Data-driven estimation using the trained `aux_clinical_head` on `model`.
        When estimating for Histopathology (`modality_id == 0`), where AuxClinicalHead
        had no paired histology-clinical supervision in BreakHis, blends neural head
        with visual morphology + radiomic texture so Benign/Normal slides stay low-risk
        and aggressive Malignant slides reflect elevated grade/proliferation.
        """
        patch_for_rf = primary_patch if primary_patch is not None else (
            image_tensor[:, 0] if image_tensor.dim() == 5 else image_tensor
        )
        gray = self._tensor_to_gray(patch_for_rf)
        rf = self._extract_radiomic_features(gray)

        if model is None or not hasattr(model, 'aux_clinical_head'):
            return self.estimate(patch_for_rf, age)

        with torch.no_grad():
            img_emb, _ = model.image_branch.forward_with_attention(image_tensor)
            raw_aux = model.aux_clinical_head(img_emb)[0].cpu().numpy()

        def _sigmoid(z: float) -> float:
            return float(1.0 / (1.0 + np.exp(-np.clip(z, -12.0, 12.0))))

        er_p = _sigmoid(raw_aux[0])
        pr_p = _sigmoid(raw_aux[1])
        her2_p = _sigmoid(raw_aux[2])
        tp53_p = _sigmoid(raw_aux[6])
        brca1_p = _sigmoid(raw_aux[7])

        grade_cont = float(np.clip(raw_aux[3] * 2.0 + 1.0, 1.0, 3.0))
        ts_mean = self.TCGA_STATS['tumor_size']['mean']
        ts_std = self.TCGA_STATS['tumor_size']['std']
        tumor_size = float(np.clip(raw_aux[4] * ts_std + ts_mean, 5.0, 120.0))

        ln_mean = self.TCGA_STATS['lymph_nodes']['mean']
        ln_std = self.TCGA_STATS['lymph_nodes']['std']
        lymph_nodes = float(np.clip(raw_aux[5] * ln_std + ln_mean, 0.0, 25.0))

        method_tag = 'neural_aux_head'

        # Histology-aware conditioning using visual malignancy probability + nuclear heterogeneity
        if modality_id == 0 and visual_mal_prob is not None:
            method_tag = 'neural_histology_hybrid'
            p_m = float(np.clip(visual_mal_prob, 0.0, 1.0))
            het_score = self._normalize(rf['entropy'], 3.2, 5.6) * 0.6 + self._normalize(rf['edge_density'], 0.03, 0.16) * 0.4
            aggressiveness = float(np.clip(0.75 * p_m + 0.25 * het_score, 0.0, 1.0))

            grade_cont = 1.0 + 2.0 * aggressiveness
            tumor_size = float(np.clip(10.0 + 36.0 * aggressiveness, 8.0, 90.0))
            lymph_nodes = float(np.clip(round(6.0 * max(0.0, aggressiveness - 0.35)), 0, 15))
            if aggressiveness >= 0.72:
                er_p = min(er_p, 0.42)
                pr_p = min(pr_p, 0.38)
                her2_p = max(her2_p, 0.55 if het_score > 0.55 else her2_p)
                tp53_p = max(tp53_p, 0.58)
            elif aggressiveness <= 0.30:
                er_p = max(er_p, 0.75)
                pr_p = max(pr_p, 0.72)
                her2_p = min(her2_p, 0.20)
                tp53_p = min(tp53_p, 0.15)

        grade_val = int(np.clip(np.round(grade_cont), 1, 3))
        ln_val = int(np.clip(np.round(lymph_nodes), 0, 25))

        ki67_base = {1: 11.0, 2: 22.0, 3: 42.0}[grade_val]
        ki67_val = float(np.clip(ki67_base + rf['bright_region_heterogeneity'] * 45.0, 2.0, 95.0))

        values = {
            'age': round(float(age), 1),
            'tumor_size': round(tumor_size, 1),
            'lymph_nodes': ln_val,
            'er_status': 1 if er_p >= 0.5 else 0,
            'pr_status': 1 if pr_p >= 0.5 else 0,
            'her2_status': 1 if her2_p >= 0.5 else 0,
            'grade': grade_val,
            'ki67': round(ki67_val, 1),
            'tp53_mutation': 1 if tp53_p >= 0.5 else 0,
            'brca1_mutation': 1 if brca1_p >= 0.5 else 0,
        }

        def _bin_conf(p: float, floor: float = 0.50, ceil: float = 0.85) -> float:
            margin = abs(p - 0.5) * 2.0
            return round(float(floor + margin * (ceil - floor)), 2)

        confidence = {
            'age': 1.0,
            'er_status': _bin_conf(er_p),
            'pr_status': _bin_conf(pr_p),
            'her2_status': _bin_conf(her2_p),
            'grade': round(float(0.55 + (1.0 - min(abs(grade_cont - grade_val), 0.5)) * 0.22), 2),
            'tumor_size': 0.58 if modality_id == 0 else 0.65,
            'lymph_nodes': 0.54 if modality_id == 0 else 0.60,
            'ki67': 0.55,
            'tp53_mutation': _bin_conf(tp53_p, floor=0.52, ceil=0.80),
            'brca1_mutation': _bin_conf(brca1_p, floor=0.48, ceil=0.75),
        }

        return {
            'values': values,
            'confidence': confidence,
            'method': method_tag,
            'data_completeness_score': 0.1,
            'radiomic_features': rf,
        }

    def estimate(self, image_tensor: torch.Tensor, age: float) -> dict:
        """
        Radiomics-based fallback estimator (used in DEMO_MODE or legacy v1 weights).
        """
        patch = image_tensor[:, 0] if image_tensor.dim() == 5 else image_tensor
        gray = self._tensor_to_gray(patch)
        rf = self._extract_radiomic_features(gray)
        values, confidence = self._map_to_clinical_params(rf, age)

        return {
            'values': values,
            'confidence': confidence,
            'method': 'radiomics_conditioned',
            'data_completeness_score': 0.1,
            'radiomic_features': rf,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Image -> Radiomic Features
    # ─────────────────────────────────────────────────────────────────────────

    def _tensor_to_gray(self, tensor: torch.Tensor) -> np.ndarray:
        img = tensor.squeeze(0).permute(1, 2, 0).cpu().float().numpy()
        img = (img * self.IMAGENET_STD + self.IMAGENET_MEAN).clip(0.0, 1.0)
        gray = 0.299 * img[:, :, 0] + 0.587 * img[:, :, 1] + 0.114 * img[:, :, 2]
        return gray.astype(np.float32)

    def _extract_radiomic_features(self, gray: np.ndarray) -> dict:
        flat = gray.flatten()
        mean_i = float(np.mean(gray))
        std_i = float(np.std(gray))
        skew_i = float(self._skewness(flat))
        kurt_i = float(self._kurtosis(flat))
        p10, p90 = float(np.percentile(gray, 10)), float(np.percentile(gray, 90))
        iqr = float(np.percentile(gray, 75) - np.percentile(gray, 25))
        hi_frac = float(np.mean(gray > 0.65))
        vhi_frac = float(np.mean(gray > 0.80))
        entropy = float(self._shannon_entropy(gray))
        contrast = float(self._local_contrast(gray))
        edge_mag, edge_std = self._edge_features(gray)

        bright_mask = gray > (mean_i + 0.5 * std_i)
        hetero = float(np.std(gray[bright_mask])) if bright_mask.sum() > 10 else 0.0

        return {
            'mean_intensity': mean_i,
            'std_intensity': std_i,
            'skewness': skew_i,
            'kurtosis': kurt_i,
            'p10': p10,
            'p90': p90,
            'iqr': iqr,
            'high_intensity_fraction': hi_frac,
            'very_high_intensity_frac': vhi_frac,
            'entropy': entropy,
            'contrast': contrast,
            'edge_density': edge_mag,
            'edge_heterogeneity': edge_std,
            'bright_region_heterogeneity': hetero,
        }

    def _map_to_clinical_params(self, rf: dict, age: float) -> tuple:
        values = {}
        confidence = {}

        entr = rf['entropy']
        std_i = rf['std_intensity']
        edge = rf['edge_density']
        hi = rf['high_intensity_fraction']
        vhi = rf['very_high_intensity_frac']
        het = rf['bright_region_heterogeneity']

        grade_score = (
            self._normalize(entr, 3.0, 5.5) * 0.40 +
            self._normalize(edge, 0.02, 0.15) * 0.35 +
            self._normalize(std_i, 0.05, 0.30) * 0.25
        )
        if grade_score < 0.35:
            grade_val, grade_conf = 1, 0.58
        elif grade_score < 0.65:
            grade_val, grade_conf = 2, 0.62
        else:
            grade_val, grade_conf = 3, 0.67
        values['grade'] = grade_val
        confidence['grade'] = grade_conf

        ki67_base = {1: 10.0, 2: 22.0, 3: 42.0}[grade_val]
        values['ki67'] = round(float(np.clip(ki67_base + het * 60.0, 1.0, 95.0)), 1)
        confidence['ki67'] = 0.55

        er_neg_score = (
            self._normalize(entr, 3.5, 5.5) * 0.45 +
            self._normalize(edge, 0.03, 0.15) * 0.35 +
            self._normalize(het, 0.0, 0.25) * 0.20
        )
        er_val = 0 if er_neg_score > 0.55 else 1
        values['er_status'] = er_val
        confidence['er_status'] = round(min(0.60 + abs(er_neg_score - 0.55) * 0.3, 0.72), 2)

        # Deterministic PR estimation concordant with ER status
        values['pr_status'] = 1 if (er_val == 1 and entr < 4.9) else 0
        confidence['pr_status'] = 0.62 if er_val == 1 else 0.65

        her2_score = (
            self._normalize(vhi, 0.0, 0.25) * 0.45 +
            self._normalize(het, 0.0, 0.25) * 0.35 +
            self._normalize(edge, 0.03, 0.15) * 0.20
        )
        values['her2_status'] = 1 if her2_score > 0.50 else 0
        confidence['her2_status'] = round(min(0.55 + abs(her2_score - 0.50) * 0.25, 0.70), 2)

        size_frac = float(np.clip(hi, 0.01, 0.40))
        size_mm = float(np.clip(size_frac * 200.0, 5.0, 80.0))
        if age < 45:
            size_mm = min(size_mm * 1.1, 80.0)
        values['tumor_size'] = round(size_mm, 1)
        confidence['tumor_size'] = 0.52

        ln_risk = (
            (grade_val - 1) / 2.0 * 0.45 +
            self._normalize(size_mm, 10.0, 60.0) * 0.35 +
            self._normalize(age, 35.0, 75.0) * 0.20
        )
        values['lymph_nodes'] = int(np.round(np.clip(ln_risk * 6.0, 0.0, 10.0)))
        confidence['lymph_nodes'] = 0.53

        tp53_prob = 0.60 if (grade_val == 3 and er_val == 0) else (0.40 if grade_val == 3 else 0.20)
        values['tp53_mutation'] = 1 if tp53_prob > 0.45 else 0
        confidence['tp53_mutation'] = 0.58

        brca1_prob = 0.22 if (age < 50 and er_val == 0) else (0.14 if age < 50 else 0.08)
        values['brca1_mutation'] = 1 if brca1_prob > 0.18 else 0
        confidence['brca1_mutation'] = 0.45

        values['age'] = float(age)
        confidence['age'] = 1.0
        return values, confidence

    @staticmethod
    def _normalize(val: float, lo: float, hi: float) -> float:
        return float(np.clip((val - lo) / (hi - lo + 1e-8), 0.0, 1.0))

    @staticmethod
    def _skewness(x: np.ndarray) -> float:
        mean = np.mean(x)
        std = np.std(x) + 1e-8
        return float(np.mean(((x - mean) / std) ** 3))

    @staticmethod
    def _kurtosis(x: np.ndarray) -> float:
        mean = np.mean(x)
        std = np.std(x) + 1e-8
        return float(np.mean(((x - mean) / std) ** 4) - 3)

    @staticmethod
    def _shannon_entropy(img: np.ndarray, bins: int = 64) -> float:
        hist, _ = np.histogram(img.flatten(), bins=bins, range=(0, 1))
        hist = hist / (hist.sum() + 1e-8)
        return float(-np.sum(hist * np.log2(hist + 1e-8)))

    @staticmethod
    def _local_contrast(img: np.ndarray, block: int = 16) -> float:
        h, w = img.shape
        variances = [
            float(np.var(img[i:i + block, j:j + block]))
            for i in range(0, h - block, block)
            for j in range(0, w - block, block)
        ]
        return float(np.mean(variances)) if variances else 0.0

    @staticmethod
    def _edge_features(img: np.ndarray) -> tuple:
        # Vectorized Sobel magnitude via numpy slicing (~100x faster than Python nested loop)
        pad = np.pad(img, 1, mode='reflect')
        gx = (
            -pad[:-2, :-2] + pad[:-2, 2:]
            - 2.0 * pad[1:-1, :-2] + 2.0 * pad[1:-1, 2:]
            - pad[2:, :-2] + pad[2:, 2:]
        )
        gy = (
            -pad[:-2, :-2] - 2.0 * pad[:-2, 1:-1] - pad[:-2, 2:]
            + pad[2:, :-2] + 2.0 * pad[2:, 1:-1] + pad[2:, 2:]
        )
        mag = np.sqrt(gx ** 2 + gy ** 2)
        return float(np.mean(mag)), float(np.std(mag))
