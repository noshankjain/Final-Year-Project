"""
Prediction router — OncoSight v2.0
Handles both Clinician Mode (full biomarkers) and Patient Mode (scan + age),
supports explicit/auto-detected Histopathology (H&E) and Breast Ultrasound (BUS) domains,
runs MIL multi-patch inference + Breslow-calibrated Cox prognosis + Grad-CAM++ + dual SHAP.
"""

import json
import logging
import os
import random
import time
import uuid
from typing import Optional

import numpy as np
import torch
import torch.nn.functional as F
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from app.models.fusion import MODALITY_HISTOPATHOLOGY, MODALITY_ULTRASOUND
from app.preprocessing.clinical_estimator import ClinicalEstimator
from app.preprocessing.tabular_processor import TabularProcessor
from app.preprocessing.wsi_processor import WSIProcessor
from app.schemas.predict import (
    AttentionWeights,
    ClinicalData,
    EstimatedClinicalData,
    PredictionResponse,
)
from app.xai.gradcam import GradCAMPlusPlusExplainer
from app.xai.shap_explainer import SHAPExplainer
from training.metrics import predict_survival_and_risk

router = APIRouter(tags=['predict'])
logger = logging.getLogger(__name__)


@router.post('/predict', response_model=PredictionResponse)
async def predict(
    wsi_file: UploadFile = File(..., description='Histopathology slide or Breast Ultrasound scan (PNG/JPEG/TIFF)'),
    clinical_data: Optional[str] = Form(None, description='JSON string of clinical features (age required).'),
    image_modality: Optional[str] = Form('auto', description="'auto' | 'histopathology' | 'ultrasound'"),
):
    start_time = time.time()

    # ── 1. Parse clinical data ────────────────────────────────────────────────
    if not clinical_data:
        raise HTTPException(
            status_code=400,
            detail='clinical_data form field is required (provide at least {"age": <value>})',
        )

    try:
        clinical_dict = json.loads(clinical_data)
        clinical_model = ClinicalData(**clinical_dict)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f'Invalid clinical_data JSON: {e}')

    patient_mode = not clinical_model.is_complete

    # ── 2. Save uploaded file ─────────────────────────────────────────────────
    upload_dir = os.getenv('UPLOAD_DIR', './uploads')
    os.makedirs(upload_dir, exist_ok=True)
    ext = wsi_file.filename.rsplit('.', 1)[-1] if '.' in (wsi_file.filename or '') else 'png'
    file_id = str(uuid.uuid4())
    file_path = os.path.join(upload_dir, f'{file_id}.{ext}')

    with open(file_path, 'wb') as f:
        f.write(await wsi_file.read())

    try:
        # ── 3. Detect modality & extract MIL patch bag ────────────────────────
        wsi_processor = WSIProcessor()
        image = wsi_processor.load_image(file_path)

        req_mod = (image_modality or 'auto').strip().lower()
        if req_mod in ('histopathology', 'ultrasound'):
            resolved_modality = req_mod
        else:
            resolved_modality = wsi_processor.detect_image_modality(image)

        modality_id = MODALITY_ULTRASOUND if resolved_modality == 'ultrasound' else MODALITY_HISTOPATHOLOGY
        bag_tensor, pil_patches = wsi_processor.extract_mil_bag(
            image, n_patches=5, modality=resolved_modality
        )
        patch_count = len(pil_patches)

        # ── 4. Clinical estimation (Patient Mode) ─────────────────────────────
        from app.main import breslow_stats, model as loaded_model

        demo_mode = os.getenv('DEMO_MODE', 'True').lower() == 'true' or loaded_model is None
        estimator = ClinicalEstimator()

        if patient_mode:
            if not demo_mode:
                # Compute unbiased visual probability first for histopathology Patient Mode conditioning
                visual_mal_prob = None
                if modality_id == MODALITY_HISTOPATHOLOGY:
                    with torch.no_grad():
                        vis_out = loaded_model(
                            bag_tensor,
                            torch.zeros((1, 10), dtype=torch.float32),
                            modality_id=torch.tensor([modality_id], dtype=torch.long),
                            has_image=torch.tensor([True], dtype=torch.bool),
                            has_tabular=torch.tensor([False], dtype=torch.bool),
                            return_details=True,
                        )
                        visual_mal_prob = float(F.softmax(vis_out['diagnosis_logits'], dim=1)[0, 1])

                est_result = estimator.estimate_with_model(
                    loaded_model,
                    bag_tensor,
                    clinical_model.age,
                    primary_patch=bag_tensor[:, 0],
                    modality_id=modality_id,
                    visual_mal_prob=visual_mal_prob,
                )
            else:
                est_result = estimator.estimate(bag_tensor[:, 0], clinical_model.age)

            final_values = dict(est_result['values'])
            user_dict = clinical_model.model_dump(exclude_none=False)
            for feat in ClinicalData.model_fields:
                if feat == 'age':
                    continue
                user_val = user_dict.get(feat)
                if user_val is not None:
                    final_values[feat] = user_val
                    est_result['confidence'][feat] = 1.0

            estimated_clinical_meta = EstimatedClinicalData(
                values={k: float(v) for k, v in final_values.items()},
                confidence=est_result['confidence'],
                method=est_result['method'],
                data_completeness_score=round(clinical_model.known_field_count / 10.0, 2),
            )
        else:
            final_values = clinical_model.model_dump()
            estimated_clinical_meta = EstimatedClinicalData(
                values={k: float(v) for k, v in final_values.items()},
                confidence={k: 1.0 for k in final_values},
                method='user_provided',
                data_completeness_score=1.0,
            )

        # ── 5. Tabular preprocessing ──────────────────────────────────────────
        tab_processor = TabularProcessor()
        tab_tensor = tab_processor.process(final_values)

        # ── 6. Inference + XAI (Grad-CAM++ + Dual SHAP + Attention) ───────────
        cam_filename = f'gradcam_{file_id}.png'
        cam_path = os.path.join(upload_dir, cam_filename)

        if demo_mode:
            diagnosis, confidence, risk_score, survival, diag_shap, prog_shap, attn_weights = _demo_predict(
                final_values, patient_mode, patch_count
            )
            pil_patches[0].resize((224, 224)).save(cam_path)
            model_ver = '2.0.0-demo'
        else:
            (
                diagnosis, confidence, risk_score, survival,
                diag_shap, prog_shap, attn_weights, best_patch_idx
            ) = _real_predict(
                loaded_model, breslow_stats, bag_tensor, tab_tensor, final_values, modality_id
            )
            _generate_gradcam_pp(
                loaded_model,
                bag_tensor[:, best_patch_idx],
                tab_tensor,
                pil_patches[best_patch_idx],
                cam_path,
                modality_id,
            )
            model_ver = getattr(loaded_model, 'MODEL_VERSION', '2.0.0')

        gradcam_url = f'/uploads/{cam_filename}'

        # ── 7. Confidence interval (widens with missing biomarkers) ───────────
        completeness = estimated_clinical_meta.data_completeness_score
        ci_half_width = 0.03 + (1.0 - completeness) * 0.12
        conf_lower = float(np.clip(confidence - ci_half_width, 0.01, 0.99))
        conf_upper = float(np.clip(confidence + ci_half_width, 0.01, 0.99))

        processing_time = (time.time() - start_time) * 1000

        return PredictionResponse(
            diagnosis=diagnosis,
            confidence=round(confidence, 4),
            confidence_lower=round(conf_lower, 4),
            confidence_upper=round(conf_upper, 4),
            prognosis_score=round(risk_score, 4),
            survival_probability=round(survival, 4),
            gradcam_image_path=gradcam_url,
            shap_values=diag_shap,
            prognosis_shap_values=prog_shap,
            attention_weights=attn_weights,
            xai_method='Grad-CAM++ & SHAP',
            image_modality=resolved_modality,
            patch_count=patch_count,
            processing_time_ms=round(processing_time, 1),
            model_version=model_ver,
            demo_mode=demo_mode,
            patient_mode=patient_mode,
            estimated_clinical_data=estimated_clinical_meta,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Prediction failed")
        raise HTTPException(status_code=500, detail=str(e))


def _real_predict(
    loaded_model,
    breslow_stats: dict,
    bag_tensor: torch.Tensor,
    tab_tensor: torch.Tensor,
    clinical_values: dict,
    modality_id: int,
):
    """Run trained MultiModalCancerModel v2 + calibrated Breslow Cox survival + Dual SHAP."""
    tab_batch = tab_tensor.unsqueeze(0) if tab_tensor.dim() == 1 else tab_tensor
    mod_tensor = torch.tensor([modality_id], dtype=torch.long)
    has_img = torch.tensor([True], dtype=torch.bool)
    has_tab = torch.tensor([True], dtype=torch.bool)

    with torch.no_grad():
        out = loaded_model(
            bag_tensor,
            tab_batch,
            modality_id=mod_tensor,
            has_image=has_img,
            has_tabular=has_tab,
            return_details=True,
        )

    probs = F.softmax(out['diagnosis_logits'], dim=1)[0]
    p_mal = float(probs[1])
    diagnosis = 'malignant' if p_mal >= 0.5 else 'benign'
    # Confidence reflects probability of the predicted class
    confidence = p_mal if diagnosis == 'malignant' else (1.0 - p_mal)

    # Calibrated Cox survival probability (fixed inversion bug: survival & risk move oppositely!)
    log_risk = float(out['prognosis_log_risk'][0, 0])
    risk_score, survival_prob = predict_survival_and_risk(log_risk, breslow_stats)

    pw = out['patch_weights'][0].cpu().numpy().tolist()
    mw = out['modality_weights'][0].cpu().numpy().tolist()
    best_patch_idx = int(np.argmax(pw)) if len(pw) > 0 else 0

    attn_weights = AttentionWeights(
        image=round(float(mw[0]), 4),
        clinical=round(float(mw[1]), 4),
        patch_weights=[round(float(w), 4) for w in pw],
    )

    try:
        explainer = SHAPExplainer(loaded_model)
        diag_shap, prog_shap = explainer.explain_both(out['img_emb'], tab_batch, mod_tensor)
    except Exception as e:
        logger.warning(f"SHAP computation fallback: {e}")
        diag_shap, prog_shap = _demo_shap(clinical_values, diagnosis)

    return diagnosis, confidence, risk_score, survival_prob, diag_shap, prog_shap, attn_weights, best_patch_idx


def _generate_gradcam_pp(
    loaded_model,
    patch_tensor: torch.Tensor,
    tab_tensor: torch.Tensor,
    original_pil,
    cam_path: str,
    modality_id: int,
) -> None:
    try:
        tab_batch = tab_tensor.unsqueeze(0) if tab_tensor.dim() == 1 else tab_tensor
        mod_tensor = torch.tensor([modality_id], dtype=torch.long)
        gcam = GradCAMPlusPlusExplainer(loaded_model)
        heatmap = gcam.generate(patch_tensor, tab_batch, target_class=1, modality_id=mod_tensor)
        overlay = gcam.overlay_on_image(original_pil, heatmap)
        overlay.save(cam_path)
    except Exception as e:
        logger.warning(f"Grad-CAM++ failed: {e}; falling back to original patch.")
        original_pil.resize((224, 224)).save(cam_path)


def _demo_predict(clinical: dict, patient_mode: bool, patch_count: int):
    er = clinical.get('er_status', 1)
    her2 = clinical.get('her2_status', 0)
    grade = clinical.get('grade', 2)
    ki67 = clinical.get('ki67', 22.0)
    tp53 = clinical.get('tp53_mutation', 0)

    if her2 == 1 and grade == 3:
        risk = 0.72
    elif er == 0 and tp53 == 1:
        risk = 0.68
    elif grade == 3 and ki67 > 30:
        risk = 0.62
    elif er == 1 and grade == 1:
        risk = 0.22
    else:
        risk = 0.42

    seed = abs(hash(tuple(sorted((k, round(float(v), 2)) for k, v in clinical.items())))) % (2 ** 31)
    rng = random.Random(seed)
    noise_range = 0.08 if patient_mode else 0.05
    risk = float(np.clip(risk + rng.uniform(-noise_range, noise_range), 0.05, 0.95))

    diagnosis = 'malignant' if risk > 0.50 else 'benign'
    confidence = float(np.clip(0.55 + abs(risk - 0.50), 0.54, 0.95))
    survival = float(np.clip(1.0 - risk * 0.85, 0.12, 0.96))
    diag_shap, prog_shap = _demo_shap(clinical, diagnosis)
    pw = [round(1.0 / max(patch_count, 1), 4)] * max(patch_count, 1)
    attn_weights = AttentionWeights(image=0.58, clinical=0.42, patch_weights=pw)
    return diagnosis, confidence, risk, survival, diag_shap, prog_shap, attn_weights


def _demo_shap(clinical: dict, diagnosis: str) -> tuple[dict, dict]:
    seed = abs(hash(diagnosis + str(sorted(clinical.items())))) % (2 ** 31)
    rng = random.Random(seed)
    direction = 1.0 if diagnosis == 'malignant' else -1.0

    diag_shap = {
        'tumor_size': round(direction * 0.15 * rng.uniform(0.8, 1.2), 4),
        'grade': round(direction * 0.20 * rng.uniform(0.8, 1.2), 4),
        'ki67': round(direction * 0.17 * rng.uniform(0.8, 1.2), 4),
        'er_status': round(-direction * 0.18 * rng.uniform(0.8, 1.2), 4),
        'her2_status': round(direction * 0.14 * rng.uniform(0.8, 1.2), 4),
        'lymph_nodes': round(direction * 0.12 * rng.uniform(0.8, 1.2), 4),
        'tp53_mutation': round(direction * 0.11 * rng.uniform(0.8, 1.2), 4),
        'pr_status': round(-direction * 0.10 * rng.uniform(0.8, 1.2), 4),
        'age': round(direction * 0.08 * rng.uniform(0.8, 1.2), 4),
        'brca1_mutation': round(direction * 0.06 * rng.uniform(0.8, 1.2), 4),
    }
    prog_shap = {
        'lymph_nodes': round(0.24 * rng.uniform(0.8, 1.2), 4),
        'tumor_size': round(0.19 * rng.uniform(0.8, 1.2), 4),
        'grade': round(0.16 * rng.uniform(0.8, 1.2), 4),
        'tp53_mutation': round(0.12 * rng.uniform(0.8, 1.2), 4),
        'er_status': round(-0.15 * rng.uniform(0.8, 1.2), 4),
        'age': round(0.11 * rng.uniform(0.8, 1.2), 4),
        'her2_status': round(0.08 * rng.uniform(0.8, 1.2), 4),
        'pr_status': round(-0.07 * rng.uniform(0.8, 1.2), 4),
        'ki67': round(0.09 * rng.uniform(0.8, 1.2), 4),
        'brca1_mutation': round(0.05 * rng.uniform(0.8, 1.2), 4),
    }
    return diag_shap, prog_shap
