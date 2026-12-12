"""
OncoSight v2.0 Full Training Pipeline
======================================
Trains MultiModalCancerModel end-to-end with:
  1. Patient-disjoint BreakHis H&E Histopathology (40X, 100X, 200X, 400X) via MIL bags
  2. Kaggle Breast Ultrasound + Clinical + METABRIC mutations
  3. Non-overlapping METABRIC Clinical + Mutation Cohort for right-censored Cox survival
  4. Multi-task losses (task-masked):
       - Diagnosis CrossEntropy (class-weighted) on BreakHis + Kaggle
       - Cox Proportional Hazards Partial Likelihood on real survival patients (Kaggle + METABRIC)
       - Auxiliary Neural Clinical Head loss (BCE + SmoothL1) on Kaggle paired images
  5. Breslow Baseline Survival calibration S0(60m) + Clinical SHAP background export
"""

import json
import os
import sys
import time
import numpy as np
import torch
import torch.nn as nn
from sklearn.metrics import accuracy_score, f1_score, roc_auc_score, classification_report
from torch.utils.data import DataLoader, Subset, WeightedRandomSampler
from tqdm import tqdm

if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

from app.models.multimodal import MultiModalCancerModel
from training.dataset import (
    BreakHisDataset,
    METABRICClinicalDataset,
    MultiModalKaggleDataset,
    build_datasets,
)
from training.metrics import (
    concordance_index,
    cox_ph_loss,
    fit_breslow_s0,
)

# ─── Paths ────────────────────────────────────────────────────────────────────
_ML_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROJECT_DIR = os.path.dirname(_ML_DIR)
_DATASETS = os.path.join(_PROJECT_DIR, 'Datasets')

KAGGLE_ROOT = os.path.join(_DATASETS, 'Multi-Modal Breast Cancer Dataset(kaggle)', 'dataset')
BREAKHIS_ROOT = os.path.join(_DATASETS, 'BreakHis - Breast Cancer Histopathological Database', 'dataset_cancer_v1')
METABRIC_DIR = os.path.join(_DATASETS, 'brca_metabric_clinical')
WEIGHTS_DIR = os.path.join(_ML_DIR, 'weights')

# ─── Hyperparameters ──────────────────────────────────────────────────────────
EPOCHS = 9
BATCH_SIZE = 24
LR = 3e-4
WEIGHT_DECAY = 1e-4
PATIENCE = 4
DIAG_WEIGHT = 1.0
PROG_WEIGHT = 0.35
AUX_WEIGHT = 0.25
TRAIN_K_PATCHES = 2
EVAL_K_PATCHES = 4
BREAKHIS_EPOCH_CAP = 1000  # Rotating subset across all 56 train patients (~4-5 min/epoch on CPU)


def compute_aux_loss(aux_pred: torch.Tensor, aux_true: torch.Tensor) -> torch.Tensor:
    """
    AuxClinicalHead layout:
      [0] er (BCE), [1] pr (BCE), [2] her2 (BCE), [3] grade_norm (SmoothL1),
      [4] tumor_size_z (SmoothL1), [5] lymph_nodes_z (SmoothL1), [6] tp53 (BCE), [7] brca1 (BCE)
    """
    bce = nn.BCEWithLogitsLoss()
    reg = nn.SmoothL1Loss()
    bin_idx = [0, 1, 2, 6, 7]
    reg_idx = [3, 4, 5]
    return bce(aux_pred[:, bin_idx], aux_true[:, bin_idx]) + reg(aux_pred[:, reg_idx], aux_true[:, reg_idx])


def _build_epoch_loader(components: dict, epoch: int, rng: np.random.Generator) -> DataLoader:
    """
    Build balanced training DataLoader combining:
      - All Kaggle Multimodal train samples (~546)
      - All METABRIC Clinical survival train samples (~840, 0ms image cost)
      - Stratified rotating subset of BreakHis train samples (covering all magnifications & patients)
    """
    subsets = []
    weights = []

    if 'kaggle' in components:
        ds_k = components['kaggle']
        subsets.append(ds_k)
        # Upweight Kaggle ultrasound + aux slightly so both modalities stay crisp
        for r in ds_k.records:
            w = 1.8 if r['diagnosis'] == 1 else 1.2
            weights.append(w)

    if 'metabric' in components:
        ds_m = components['metabric']
        subsets.append(ds_m)
        for r in ds_m.records:
            weights.append(1.4 if r['survival_event'] == 1 else 1.0)

    if 'breakhis' in components:
        ds_bh = components['breakhis']
        n_total = len(ds_bh)
        indices = np.arange(n_total)
        rng.shuffle(indices)
        take = min(BREAKHIS_EPOCH_CAP, n_total)
        # Rotate deterministically plus random intra-epoch shuffle
        start = ((epoch - 1) * take) % n_total
        chosen = []
        for offset in range(take):
            chosen.append(int((start + offset) % n_total))
        sub_bh = Subset(ds_bh, chosen)
        subsets.append(sub_bh)

        bh_diag = [ds_bh.records[i]['diagnosis'] for i in chosen]
        n_mal = max(sum(bh_diag), 1)
        n_ben = max(len(bh_diag) - n_mal, 1)
        w_ben = len(bh_diag) / (2.0 * n_ben)
        w_mal = len(bh_diag) / (2.0 * n_mal)
        for d in bh_diag:
            weights.append(w_mal if d == 1 else w_ben)

    from torch.utils.data import ConcatDataset
    epoch_ds = ConcatDataset(subsets)
    sampler = WeightedRandomSampler(weights, num_samples=len(epoch_ds), replacement=True)
    return DataLoader(epoch_ds, batch_size=BATCH_SIZE, sampler=sampler, num_workers=0, drop_last=True)


def train_epoch(model, loader, optimizer, diag_criterion, device, epoch_rng):
    model.train()
    total_loss = 0.0
    total_diag_loss = 0.0
    total_cox_loss = 0.0
    n_steps = 0

    all_probs, all_labels = [], []

    pbar = tqdm(loader, desc='  Train', leave=False, ncols=96)
    for batch in pbar:
        imgs = batch['image'].to(device)
        tabs = batch['tabular'].to(device)
        mod_id = batch['modality_id'].to(device)
        has_img = batch['has_image'].to(device)
        has_tab = batch['has_tabular'].to(device)

        dlabs = batch['diagnosis'].to(device)
        has_diag = batch['has_diagnosis'].to(device)

        stimes = batch['survival_time'].to(device)
        sevents = batch['survival_event'].to(device)
        has_surv = batch['has_survival'].to(device)

        aux_true = batch['aux_targets'].to(device)
        has_aux = batch['has_aux_clinical'].to(device)

        # Modality dropout (15%) on Kaggle bimodal rows so visual & clinical work independently
        both_mask = has_img & has_tab
        if both_mask.any():
            drop_r = torch.rand(both_mask.size(0), device=device)
            drop_tab = both_mask & (drop_r < 0.15)
            has_tab = has_tab & (~drop_tab)

        optimizer.zero_grad()
        out = model(
            imgs, tabs,
            modality_id=mod_id,
            has_image=has_img,
            has_tabular=has_tab,
            return_details=True,
        )

        loss = out['diagnosis_logits'].sum() * 0.0

        # 1. Diagnosis Cross-Entropy (BreakHis + Kaggle)
        if has_diag.any():
            l_diag = diag_criterion(out['diagnosis_logits'][has_diag], dlabs[has_diag])
            loss = loss + DIAG_WEIGHT * l_diag
            total_diag_loss += float(l_diag.item())

            probs = torch.softmax(out['diagnosis_logits'][has_diag].detach(), dim=1)[:, 1].cpu().numpy()
            all_probs.extend(probs.tolist())
            all_labels.extend(dlabs[has_diag].cpu().numpy().tolist())

        # 2. Cox Partial Likelihood Survival Loss (Kaggle + METABRIC only; BreakHis masked)
        if has_surv.sum() >= 2 and sevents[has_surv].sum() >= 1:
            l_cox = cox_ph_loss(
                out['prognosis_log_risk'][has_surv],
                stimes[has_surv],
                sevents[has_surv],
            )
            loss = loss + PROG_WEIGHT * l_cox
            total_cox_loss += float(l_cox.item())

        # 3. Auxiliary Clinical Estimator Loss (paired Kaggle ultrasound + biomarkers)
        if has_aux.any():
            l_aux = compute_aux_loss(out['aux_clinical'][has_aux], aux_true[has_aux])
            loss = loss + AUX_WEIGHT * l_aux

        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
        optimizer.step()

        total_loss += float(loss.item())
        n_steps += 1
        pbar.set_postfix({'loss': f'{loss.item():.3f}'})

    train_auc = roc_auc_score(all_labels, all_probs) if len(set(all_labels)) > 1 else 0.5
    return {
        'loss': total_loss / max(n_steps, 1),
        'diag_loss': total_diag_loss / max(n_steps, 1),
        'cox_loss': total_cox_loss / max(n_steps, 1),
        'auc': float(train_auc),
    }


@torch.no_grad()
def evaluate_loader(model, loader, diag_criterion, device) -> dict:
    model.eval()
    total_loss = 0.0
    n_steps = 0

    diag_probs, diag_labels, diag_sources = [], [], []
    surv_risks, surv_times, surv_events = [], [], []

    for batch in tqdm(loader, desc='  Eval', leave=False, ncols=96):
        imgs = batch['image'].to(device)
        tabs = batch['tabular'].to(device)
        mod_id = batch['modality_id'].to(device)
        has_img = batch['has_image'].to(device)
        has_tab = batch['has_tabular'].to(device)

        dlabs = batch['diagnosis'].to(device)
        has_diag = batch['has_diagnosis'].to(device)
        stimes = batch['survival_time'].to(device)
        sevents = batch['survival_event'].to(device)
        has_surv = batch['has_survival'].to(device)

        out = model(
            imgs, tabs,
            modality_id=mod_id,
            has_image=has_img,
            has_tabular=has_tab,
            return_details=True,
        )

        step_loss = 0.0
        if has_diag.any():
            step_loss += float(diag_criterion(out['diagnosis_logits'][has_diag], dlabs[has_diag]).item())
            p = torch.softmax(out['diagnosis_logits'][has_diag], dim=1)[:, 1].cpu().numpy()
            l = dlabs[has_diag].cpu().numpy()
            srcs = [s for s, flag in zip(batch['source'], has_diag.cpu().tolist()) if flag]
            diag_probs.extend(p.tolist())
            diag_labels.extend(l.tolist())
            diag_sources.extend(srcs)

        if has_surv.any():
            r = out['prognosis_log_risk'][has_surv].squeeze(-1).cpu().numpy()
            t = stimes[has_surv].cpu().numpy()
            e = sevents[has_surv].cpu().numpy()
            surv_risks.extend(r.tolist())
            surv_times.extend(t.tolist())
            surv_events.extend(e.tolist())
            if has_surv.sum() >= 2 and sevents[has_surv].sum() >= 1:
                step_loss += PROG_WEIGHT * float(
                    cox_ph_loss(out['prognosis_log_risk'][has_surv], stimes[has_surv], sevents[has_surv]).item()
                )

        total_loss += step_loss
        n_steps += 1

    def _diag_metrics(probs_sub, labels_sub):
        if len(probs_sub) == 0 or len(set(labels_sub)) < 2:
            return {'n': len(probs_sub), 'auc': 0.5, 'acc': 0.0, 'f1': 0.0}
        preds = [1 if p >= 0.5 else 0 for p in probs_sub]
        return {
            'n': len(probs_sub),
            'auc': round(float(roc_auc_score(labels_sub, probs_sub)), 4),
            'acc': round(float(accuracy_score(labels_sub, preds)), 4),
            'f1': round(float(f1_score(labels_sub, preds, zero_division=0)), 4),
        }

    overall_diag = _diag_metrics(diag_probs, diag_labels)
    bh_idx = [i for i, s in enumerate(diag_sources) if s == 'breakhis']
    kg_idx = [i for i, s in enumerate(diag_sources) if s == 'kaggle']
    bh_diag = _diag_metrics([diag_probs[i] for i in bh_idx], [diag_labels[i] for i in bh_idx])
    kg_diag = _diag_metrics([diag_probs[i] for i in kg_idx], [diag_labels[i] for i in kg_idx])

    c_idx = concordance_index(surv_times, surv_events, surv_risks) if len(surv_risks) >= 2 else 0.5

    return {
        'loss': round(total_loss / max(n_steps, 1), 4),
        'overall': overall_diag,
        'breakhis': bh_diag,
        'kaggle': kg_diag,
        'c_index': round(float(c_idx), 4),
        'diag_probs': diag_probs,
        'diag_labels': diag_labels,
        'surv_risks': surv_risks,
        'surv_times': surv_times,
        'surv_events': surv_events,
    }


def main():
    torch.set_num_threads(min(os.cpu_count() or 6, 8))
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    os.makedirs(WEIGHTS_DIR, exist_ok=True)

    print('=' * 68)
    print('  OncoSight v2.0 -- Patient-Disjoint Multimodal MIL + Cox Training')
    print(f'  Device: {device} | Threads: {torch.get_num_threads()} | MIL Patches: train={TRAIN_K_PATCHES}, test={EVAL_K_PATCHES}')
    print('=' * 68)

    # 1. Load Datasets
    train_ds, train_comps = build_datasets(
        KAGGLE_ROOT, BREAKHIS_ROOT, METABRIC_DIR, split='train', k_patches=TRAIN_K_PATCHES
    )
    val_ds, _ = build_datasets(
        KAGGLE_ROOT, BREAKHIS_ROOT, METABRIC_DIR, split='val', k_patches=2
    )
    test_ds, _ = build_datasets(
        KAGGLE_ROOT, BREAKHIS_ROOT, METABRIC_DIR, split='test', k_patches=EVAL_K_PATCHES
    )

    # Save 50 representative normalized clinical rows for real SHAP explainer background
    bg_rows = []
    if 'metabric' in train_comps:
        bg_rows.extend([r['tabular'] for r in train_comps['metabric'].records[:35]])
    if 'kaggle' in train_comps:
        bg_rows.extend([r['tabular'] for r in train_comps['kaggle'].records[:15]])
    if bg_rows:
        np.save(os.path.join(WEIGHTS_DIR, 'clinical_background.npy'), np.array(bg_rows, dtype=np.float32))
        print(f'Saved real SHAP clinical background matrix: shape=({len(bg_rows)}, 10)')

    val_loader = DataLoader(val_ds, batch_size=BATCH_SIZE, shuffle=False, num_workers=0)
    test_loader = DataLoader(test_ds, batch_size=16, shuffle=False, num_workers=0)

    # Balanced sampling already handles class imbalance in WeightedRandomSampler;
    # keep unweighted CrossEntropyLoss to avoid double-penalizing the majority class.
    diag_criterion = nn.CrossEntropyLoss()

    # 3. Model & Optimizer
    model = MultiModalCancerModel(pretrained_backbone=True).to(device)
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    print(f'Trainable parameters: {trainable_params:,}\n')

    optimizer = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=WEIGHT_DECAY)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=EPOCHS, eta_min=1e-6)

    best_score = -1.0
    best_epoch = 0
    patience = 0
    history = []
    rng = np.random.default_rng(42)

    best_ckpt_path = os.path.join(WEIGHTS_DIR, 'multimodal_best.pth')
    last_ckpt_path = os.path.join(WEIGHTS_DIR, 'multimodal_last.pth')

    print(f'{"Ep":>3} | {"TrLoss":>7} {"TrAUC":>6} | {"ValAUC":>6} {"BH_AUC":>6} {"KG_AUC":>6} {"C-Idx":>6} | {"Score":>6}')
    print('-' * 68)

    for epoch in range(1, EPOCHS + 1):
        t0 = time.time()
        train_loader = _build_epoch_loader(train_comps, epoch, rng)
        tr = train_epoch(model, train_loader, optimizer, diag_criterion, device, rng)
        va = evaluate_loader(model, val_loader, diag_criterion, device)
        scheduler.step()

        # Composite model selection: balances patient-disjoint diagnosis & survival C-index
        composite = 0.70 * va['overall']['auc'] + 0.30 * va['c_index']
        elapsed = time.time() - t0

        print(
            f'{epoch:>3} | {tr["loss"]:>7.4f} {tr["auc"]:>6.4f} | '
            f'{va["overall"]["auc"]:>6.4f} {va["breakhis"]["auc"]:>6.4f} '
            f'{va["kaggle"]["auc"]:>6.4f} {va["c_index"]:>6.4f} | '
            f'{composite:>6.4f}  ({elapsed:.0f}s)'
        )

        history.append({
            'epoch': epoch,
            'train_loss': round(tr['loss'], 4),
            'train_auc': round(tr['auc'], 4),
            'val_loss': va['loss'],
            'val_auc': va['overall']['auc'],
            'val_acc': va['overall']['acc'],
            'val_f1': va['overall']['f1'],
            'val_breakhis_auc': va['breakhis']['auc'],
            'val_kaggle_auc': va['kaggle']['auc'],
            'val_c_index': va['c_index'],
            'composite_score': round(composite, 4),
        })

        torch.save({'model_state_dict': model.state_dict(), 'model_version': '2.0.0'}, last_ckpt_path)

        if composite > best_score:
            best_score = composite
            best_epoch = epoch
            patience = 0
            torch.save({'model_state_dict': model.state_dict(), 'model_version': '2.0.0'}, best_ckpt_path)
            print(f'    ** New BEST saved (epoch {epoch}, composite={best_score:.4f}) **')
        else:
            patience += 1
            if patience >= PATIENCE:
                print(f'Early stopping triggered at epoch {epoch}.')
                break

    # 4. Fit Breslow Baseline Survival S0(60m) using best model on survival training cohort
    print('\nFitting Breslow 5-year baseline survival estimator on survival training cohort...')
    ckpt = torch.load(best_ckpt_path, map_location=device)
    model.load_state_dict(ckpt['model_state_dict'])
    model.eval()

    surv_loaders = []
    if 'kaggle' in train_comps:
        surv_loaders.append(DataLoader(train_comps['kaggle'], batch_size=32, shuffle=False))
    if 'metabric' in train_comps:
        surv_loaders.append(DataLoader(train_comps['metabric'], batch_size=64, shuffle=False))

    tr_risks, tr_times, tr_events = [], [], []
    with torch.no_grad():
        for ld in surv_loaders:
            for b in ld:
                out = model(
                    b['image'].to(device),
                    b['tabular'].to(device),
                    modality_id=b['modality_id'].to(device),
                    has_image=b['has_image'].to(device),
                    has_tabular=b['has_tabular'].to(device),
                    return_details=True,
                )
                tr_risks.extend(out['prognosis_log_risk'].squeeze(-1).cpu().numpy().tolist())
                tr_times.extend(b['survival_time'].numpy().tolist())
                tr_events.extend(b['survival_event'].numpy().tolist())

    breslow = fit_breslow_s0(tr_risks, tr_times, tr_events, horizon_months=60.0)
    print(f'Breslow calibration: {breslow}')

    # Save enriched bundle to best checkpoint
    ckpt['breslow'] = breslow
    ckpt['best_epoch'] = best_epoch
    torch.save(ckpt, best_ckpt_path)

    # 5. Final Patient-Disjoint Test Evaluation (K=4 MIL patches)
    print('\n' + '=' * 68)
    print('  Final Test Evaluation (Strict Patient-Disjoint Splits, K=4 MIL)')
    print('=' * 68)
    te = evaluate_loader(model, test_loader, diag_criterion, device)
    print(f"Combined Diagnosis -> N={te['overall']['n']} | AUC={te['overall']['auc']} | Acc={te['overall']['acc']} | F1={te['overall']['f1']}")
    print(f"BreakHis (H&E, Patient-Disjoint 40X-400X) -> N={te['breakhis']['n']} | AUC={te['breakhis']['auc']} | Acc={te['breakhis']['acc']} | F1={te['breakhis']['f1']}")
    print(f"Kaggle (Ultrasound + Clinical)            -> N={te['kaggle']['n']} | AUC={te['kaggle']['auc']} | Acc={te['kaggle']['acc']} | F1={te['kaggle']['f1']}")
    print(f"Survival Prognosis (METABRIC+Kaggle Test) -> C-index={te['c_index']} (N={len(te['surv_risks'])})")

    preds_bin = [1 if p >= 0.5 else 0 for p in te['diag_probs']]
    print('\nClassification Report (Combined Test):')
    print(classification_report(te['diag_labels'], preds_bin, target_names=['Benign', 'Malignant']))

    summary = {
        'model_version': '2.0.0',
        'best_epoch': best_epoch,
        'best_composite_score': round(best_score, 4),
        'breslow': breslow,
        'test_combined': te['overall'],
        'test_breakhis_patient_disjoint': te['breakhis'],
        'test_kaggle_ultrasound_clinical': te['kaggle'],
        'test_survival_c_index': te['c_index'],
        'test_survival_n': len(te['surv_risks']),
        'total_epochs': len(history),
        'datasets_used': [
            'BreakHis Histopathology (40X, 100X, 200X, 400X) — strict patient-disjoint split across 81 patients',
            'Multi-Modal Breast Cancer (Kaggle) — breast ultrasound + clinical CSV + METABRIC TP53/BRCA1',
            'METABRIC Clinical & Mutations Cohort — non-overlapping patients for right-censored Cox survival',
        ],
        'history': history,
    }
    log_path = os.path.join(WEIGHTS_DIR, 'training_log.json')
    with open(log_path, 'w') as f:
        json.dump(summary, f, indent=2)
    print(f'Saved training summary -> {log_path}')


if __name__ == '__main__':
    main()
