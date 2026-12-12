"""
Standalone Patient-Disjoint Evaluation Script — OncoSight v2.0
================================================================
Evaluates saved checkpoint across:
  - BreakHis Patient-Disjoint Test (H&E 40X-400X, K=4 MIL)
  - Kaggle Multimodal Test (Ultrasound + Clinical)
  - Survival Test Cohort (METABRIC + Kaggle, Harrell's C-index)
Generates confusion matrix & evaluation_results.json without external lifelines dependency.
"""

import argparse
import json
import os
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import seaborn as sns
import torch
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix, f1_score, roc_auc_score
from torch.utils.data import DataLoader

from app.models.multimodal import MultiModalCancerModel
from training.dataset import build_datasets
from training.metrics import concordance_index

_ML_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROJECT_DIR = os.path.dirname(_ML_DIR)
_DATASETS = os.path.join(_PROJECT_DIR, 'Datasets')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--model_path', type=str, default=os.path.join(_ML_DIR, 'weights', 'multimodal_best.pth'))
    parser.add_argument('--k_patches', type=int, default=4)
    parser.add_argument('--device', type=str, default='cuda' if torch.cuda.is_available() else 'cpu')
    args = parser.parse_args()

    kaggle_root = os.path.join(_DATASETS, 'Multi-Modal Breast Cancer Dataset(kaggle)', 'dataset')
    breakhis_root = os.path.join(_DATASETS, 'BreakHis - Breast Cancer Histopathological Database', 'dataset_cancer_v1')
    metabric_dir = os.path.join(_DATASETS, 'brca_metabric_clinical')

    test_ds, _ = build_datasets(
        kaggle_root, breakhis_root, metabric_dir, split='test', k_patches=args.k_patches
    )
    loader = DataLoader(test_ds, batch_size=16, shuffle=False)

    model = MultiModalCancerModel(pretrained_backbone=False).to(args.device)
    ckpt = torch.load(args.model_path, map_location=args.device)
    state_dict = ckpt['model_state_dict'] if isinstance(ckpt, dict) and 'model_state_dict' in ckpt else ckpt
    model.load_state_dict(state_dict)
    model.eval()

    all_labels, all_probs, all_sources = [], [], []
    surv_risks, surv_times, surv_events = [], [], []

    with torch.no_grad():
        for b in loader:
            out = model(
                b['image'].to(args.device),
                b['tabular'].to(args.device),
                modality_id=b['modality_id'].to(args.device),
                has_image=b['has_image'].to(args.device),
                has_tabular=b['has_tabular'].to(args.device),
                return_details=True,
            )
            has_diag = b['has_diagnosis']
            if has_diag.any():
                probs = torch.softmax(out['diagnosis_logits'][has_diag], dim=1)[:, 1].cpu().numpy()
                all_probs.extend(probs.tolist())
                all_labels.extend(b['diagnosis'][has_diag].numpy().tolist())
                all_sources.extend([s for s, f in zip(b['source'], has_diag.tolist()) if f])

            has_surv = b['has_survival']
            if has_surv.any():
                surv_risks.extend(out['prognosis_log_risk'][has_surv].squeeze(-1).cpu().numpy().tolist())
                surv_times.extend(b['survival_time'][has_surv].numpy().tolist())
                surv_events.extend(b['survival_event'][has_surv].numpy().tolist())

    all_preds = [1 if p >= 0.5 else 0 for p in all_probs]
    auc = float(roc_auc_score(all_labels, all_probs))
    acc = float(accuracy_score(all_labels, all_preds))
    f1 = float(f1_score(all_labels, all_preds))
    c_index = concordance_index(surv_times, surv_events, surv_risks)

    def _subset_metrics(tag):
        idx = [i for i, s in enumerate(all_sources) if s == tag]
        if not idx:
            return None
        pr = [all_probs[i] for i in idx]
        lb = [all_labels[i] for i in idx]
        pd_bin = [1 if p >= 0.5 else 0 for p in pr]
        return {
            'n': len(idx),
            'auc': round(float(roc_auc_score(lb, pr)), 4),
            'acc': round(float(accuracy_score(lb, pd_bin)), 4),
            'f1': round(float(f1_score(lb, pd_bin)), 4),
        }

    cm = confusion_matrix(all_labels, all_preds)
    plt.figure(figsize=(6, 5))
    sns.heatmap(cm, annot=True, fmt='d', cmap='Blues', xticklabels=['Benign', 'Malignant'], yticklabels=['Benign', 'Malignant'])
    plt.xlabel('Predicted')
    plt.ylabel('True')
    plt.title('OncoSight v2.0 Confusion Matrix (Patient-Disjoint Test)')
    plt.savefig(os.path.join(_ML_DIR, 'weights', 'confusion_matrix.png'), bbox_inches='tight')
    plt.close()

    results = {
        'combined': {'n': len(all_labels), 'auc': round(auc, 4), 'acc': round(acc, 4), 'f1': round(f1, 4)},
        'breakhis_patient_disjoint': _subset_metrics('breakhis'),
        'kaggle_ultrasound_clinical': _subset_metrics('kaggle'),
        'c_index': round(c_index, 4),
        'classification_report': classification_report(all_labels, all_preds, target_names=['Benign', 'Malignant'], output_dict=True),
    }

    out_json = os.path.join(_ML_DIR, 'weights', 'evaluation_results.json')
    with open(out_json, 'w') as f:
        json.dump(results, f, indent=2)
    print(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
