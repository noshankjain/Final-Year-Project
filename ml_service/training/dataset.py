"""
Real Dataset Loaders — OncoSight v2.0
======================================
1. MultiModalKaggleDataset  → Grayscale Breast Ultrasound + clinical CSV + METABRIC mutations
                              (has_image=True, has_tabular=True, has_diagnosis=True, has_survival=True)
2. BreakHisDataset          → H&E Histopathology (40X, 100X, 200X, 400X) with STRICT
                              PATIENT-DISJOINT splitting (0% patient overlap train/val/test)
                              (has_image=True, has_tabular=False, has_diagnosis=True, has_survival=False)
3. METABRICClinicalDataset  → Additional ~1,200 non-overlapping METABRIC breast cancer patients
                              with real TP53/BRCA1 mutations + right-censored survival (OS_MONTHS, OS_STATUS)
                              (has_image=False, has_tabular=True, has_diagnosis=False, has_survival=True)
"""

import glob
import os
import numpy as np
import pandas as pd
import torch
from PIL import Image
from sklearn.model_selection import train_test_split
from torch.utils.data import ConcatDataset, Dataset
from torchvision import transforms

from app.models.fusion import (
    MODALITY_HISTOPATHOLOGY,
    MODALITY_TABULAR_ONLY,
    MODALITY_ULTRASOUND,
)

MODEL_FEATURES = [
    'age', 'tumor_size', 'lymph_nodes', 'er_status', 'pr_status',
    'her2_status', 'grade', 'ki67', 'tp53_mutation', 'brca1_mutation',
]

FEATURE_DEFAULTS = {
    'age': 58.5,
    'tumor_size': 27.8,
    'lymph_nodes': 2.0,
    'er_status': 1.0,
    'pr_status': 1.0,
    'her2_status': 0.0,
    'grade': 2.0,
    'ki67': 22.3,
    'tp53_mutation': 0.0,
    'brca1_mutation': 0.0,
}

CONTINUOUS_STATS = {
    'age': {'mean': 58.5, 'std': 13.2},
    'tumor_size': {'mean': 27.8, 'std': 20.1},
    'lymph_nodes': {'mean': 2.1, 'std': 4.3},
    'ki67': {'mean': 22.3, 'std': 19.8},
}


def _safe_float(val, default: float) -> float:
    try:
        v = float(val)
        return default if np.isnan(v) else v
    except Exception:
        return default


def _binary_status(raw, default: float = 0.0) -> float:
    if raw is None or (isinstance(raw, float) and np.isnan(raw)):
        return default
    if isinstance(raw, (int, float)):
        return 1.0 if float(raw) >= 0.5 else 0.0
    s = str(raw).strip().lower()
    if s in ('positive', 'pos', 'yes', '1', 'positve', 'true'):
        return 1.0
    if s in ('negative', 'neg', 'no', '0', 'false'):
        return 0.0
    return default


def _parse_event_status(raw) -> float:
    """Convert METABRIC/Kaggle OS_STATUS ('1:DECEASED' / 'Deceased') -> 1.0, living -> 0.0."""
    if raw is None or (isinstance(raw, float) and np.isnan(raw)):
        return 0.0
    s = str(raw).strip().lower()
    if 'deceased' in s or 'dead' in s or s.startswith('1'):
        return 1.0
    return 0.0


def _normalize_tabular(values: dict) -> np.ndarray:
    arr = []
    for feat in MODEL_FEATURES:
        val = _safe_float(values.get(feat), FEATURE_DEFAULTS[feat])
        if feat in CONTINUOUS_STATS:
            val = (val - CONTINUOUS_STATS[feat]['mean']) / (CONTINUOUS_STATS[feat]['std'] + 1e-8)
        arr.append(float(np.clip(val, -3.0, 3.0)))
    return np.array(arr, dtype=np.float32)


def _aux_targets_from_raw(values: dict) -> np.ndarray:
    """
    Build the 8 regression/classification targets expected by AuxClinicalHead:
      [0] er (0/1), [1] pr (0/1), [2] her2 (0/1), [3] grade_norm ((g-1)/2 in 0..1),
      [4] tumor_size_z, [5] lymph_nodes_z, [6] tp53 (0/1), [7] brca1 (0/1)
    """
    er = _safe_float(values.get('er_status'), 1.0)
    pr = _safe_float(values.get('pr_status'), 1.0)
    her2 = _safe_float(values.get('her2_status'), 0.0)
    grade_norm = float(np.clip((_safe_float(values.get('grade'), 2.0) - 1.0) / 2.0, 0.0, 1.0))
    ts_z = (_safe_float(values.get('tumor_size'), 27.8) - CONTINUOUS_STATS['tumor_size']['mean']) / (
        CONTINUOUS_STATS['tumor_size']['std'] + 1e-8
    )
    ln_z = (_safe_float(values.get('lymph_nodes'), 2.1) - CONTINUOUS_STATS['lymph_nodes']['mean']) / (
        CONTINUOUS_STATS['lymph_nodes']['std'] + 1e-8
    )
    tp53 = _safe_float(values.get('tp53_mutation'), 0.0)
    brca1 = _safe_float(values.get('brca1_mutation'), 0.0)
    return np.array(
        [er, pr, her2, grade_norm, float(np.clip(ts_z, -3.0, 3.0)), float(np.clip(ln_z, -3.0, 3.0)), tp53, brca1],
        dtype=np.float32,
    )


def _load_metabric_mutations(metabric_dir: str | None) -> tuple[set, set]:
    """Load real TP53 and BRCA1 mutated patient sets from METABRIC data_mutations.txt."""
    tp53_set, brca1_set = set(), set()
    if not metabric_dir:
        return tp53_set, brca1_set
    mut_path = os.path.join(metabric_dir, 'data_mutations.txt')
    if not os.path.exists(mut_path):
        return tp53_set, brca1_set
    try:
        df = pd.read_csv(
            mut_path,
            sep='\t',
            comment='#',
            usecols=lambda c: c in ('Hugo_Symbol', 'Tumor_Sample_Barcode'),
        )
        tp53_set = set(df[df['Hugo_Symbol'] == 'TP53']['Tumor_Sample_Barcode'].astype(str).str.strip())
        brca1_set = set(df[df['Hugo_Symbol'] == 'BRCA1']['Tumor_Sample_Barcode'].astype(str).str.strip())
    except Exception as e:
        print(f'[WARNING] Failed loading METABRIC mutations: {e}')
    return tp53_set, brca1_set


def _make_bag_transforms(split: str):
    """Transforms for producing global + local multi-patch MIL bags."""
    norm = transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])
    if split == 'train':
        global_tf = transforms.Compose([
            transforms.Resize((256, 256)),
            transforms.RandomCrop(224),
            transforms.RandomHorizontalFlip(),
            transforms.RandomVerticalFlip(),
            transforms.ColorJitter(brightness=0.18, contrast=0.18, saturation=0.12, hue=0.04),
            transforms.RandomRotation(15),
            transforms.ToTensor(),
            norm,
        ])
        patch_tf = transforms.Compose([
            transforms.RandomResizedCrop(224, scale=(0.45, 0.90), ratio=(0.85, 1.15)),
            transforms.RandomHorizontalFlip(),
            transforms.RandomVerticalFlip(),
            transforms.ColorJitter(brightness=0.18, contrast=0.18, saturation=0.12, hue=0.04),
            transforms.ToTensor(),
            norm,
        ])
    else:
        global_tf = transforms.Compose([
            transforms.Resize((256, 256)),
            transforms.CenterCrop(224),
            transforms.ToTensor(),
            norm,
        ])
        patch_tf = transforms.Compose([
            transforms.Resize((224, 224)),
            transforms.ToTensor(),
            norm,
        ])
    return global_tf, patch_tf


def _build_mil_bag(img: Image.Image, k_patches: int, global_tf, patch_tf, split: str) -> torch.Tensor:
    """Create (K, 3, 224, 224) MIL tensor from a single input image."""
    patches = [global_tf(img)]
    if k_patches <= 1:
        return torch.stack(patches, dim=0)

    if split == 'train':
        for _ in range(k_patches - 1):
            patches.append(patch_tf(img))
    else:
        # Deterministic quadrant crops covering tissue corners & center
        w, h = img.size
        hw, hh = max(w // 2, 1), max(h // 2, 1)
        boxes = [
            (0, 0, min(w, int(w * 0.65)), min(h, int(h * 0.65))),
            (max(0, int(w * 0.35)), 0, w, min(h, int(h * 0.65))),
            (0, max(0, int(h * 0.35)), min(w, int(w * 0.65)), h),
            (max(0, int(w * 0.35)), max(0, int(h * 0.35)), w, h),
            (max(0, w // 4), max(0, h // 4), min(w, 3 * w // 4), min(h, 3 * h // 4)),
        ]
        for box in boxes[: k_patches - 1]:
            crop = img.crop(box) if (w >= 64 and h >= 64 and box[2] > box[0] and box[3] > box[1]) else img
            patches.append(patch_tf(crop))
    return torch.stack(patches[:k_patches], dim=0)


def extract_breakhis_patient_id(filepath: str) -> str:
    """Parse canonical patient ID from BreakHis filename e.g. SOB_B_A-14-22549AB-40-001.png -> 14-22549AB."""
    bn = os.path.basename(filepath)
    parts = bn.split('-')
    if len(parts) >= 3:
        return f'{parts[1]}-{parts[2]}'
    return bn


class MultiModalKaggleDataset(Dataset):
    """
    780 patients combining Breast Ultrasound scans + METABRIC clinical CSV + molecular CSV
    + merged TP53/BRCA1 somatic mutations.
    """

    def __init__(
        self,
        dataset_root: str,
        metabric_dir: str | None = None,
        split: str = 'train',
        k_patches: int = 2,
        random_seed: int = 42,
    ):
        self.split = split
        self.k_patches = k_patches
        self.global_tf, self.patch_tf = _make_bag_transforms(split)

        tp53_set, brca1_set = _load_metabric_mutations(metabric_dir)

        csv2 = pd.read_csv(os.path.join(dataset_root, 'dataset2', 'patient_history_dataset.csv'))
        csv3 = pd.read_csv(os.path.join(dataset_root, 'dataset3', 'molecular_biomarker_dataset.csv'))
        csv2 = csv2.rename(columns={'Patient ID': 'patient_id'})
        csv3 = csv3.rename(columns={'Patient ID': 'patient_id'})[['patient_id', 'PR Status', '3-Gene classifier subtype']]
        df = csv2.merge(csv3, on='patient_id', how='left')

        img_dir = os.path.join(dataset_root, 'dataset1')
        records = []
        for cls_folder in ['benign', 'malignant', 'normal']:
            cls_path = os.path.join(img_dir, cls_folder, 'images')
            if not os.path.isdir(cls_path):
                continue
            for img_file in sorted(glob.glob(os.path.join(cls_path, '*.png'))):
                pid = os.path.splitext(os.path.basename(img_file))[0]
                row = df[df['patient_id'] == pid]
                if row.empty:
                    continue
                row = row.iloc[0]

                raw_cls = str(row['class']).strip().lower()
                diagnosis = 1 if raw_cls == 'malignant' else 0

                subtype = str(row.get('3-Gene classifier subtype', '')).lower()
                ki67_est = 36.0 if 'high prolif' in subtype else (14.0 if 'low prolif' in subtype else FEATURE_DEFAULTS['ki67'])

                tabular = {
                    'age': _safe_float(row.get('Age at Diagnosis'), FEATURE_DEFAULTS['age']),
                    'tumor_size': _safe_float(row.get('Tumor Size'), FEATURE_DEFAULTS['tumor_size']),
                    'lymph_nodes': _safe_float(row.get('Lymph nodes examined positive'), FEATURE_DEFAULTS['lymph_nodes']),
                    'er_status': _binary_status(row.get('ER Status'), 1.0),
                    'pr_status': _binary_status(row.get('PR Status'), 1.0),
                    'her2_status': _binary_status(row.get('HER2 Status'), 0.0),
                    'grade': _safe_float(row.get('Neoplasm Histologic Grade'), 2.0),
                    'ki67': ki67_est,
                    'tp53_mutation': 1.0 if pid in tp53_set else 0.0,
                    'brca1_mutation': 1.0 if pid in brca1_set else 0.0,
                }

                surv_time = max(_safe_float(row.get('Overall Survival (Months)'), 60.0), 0.1)
                surv_event = _parse_event_status(row.get('Overall Survival Status'))

                records.append({
                    'img_path': img_file,
                    'tabular': _normalize_tabular(tabular),
                    'aux_targets': _aux_targets_from_raw(tabular),
                    'diagnosis': diagnosis,
                    'survival_time': float(surv_time),
                    'survival_event': float(surv_event),
                    'patient_id': pid,
                })

        if not records:
            raise RuntimeError(f'No matching images found in {dataset_root}')

        self.all_patient_ids = {r['patient_id'] for r in records}

        labels = [r['diagnosis'] for r in records]
        train_idx, temp_idx = train_test_split(
            range(len(records)), test_size=0.30, stratify=labels, random_state=random_seed
        )
        temp_labels = [labels[i] for i in temp_idx]
        val_idx, test_idx = train_test_split(
            temp_idx, test_size=0.50, stratify=temp_labels, random_state=random_seed
        )

        idx_map = {'train': train_idx, 'val': val_idx, 'test': test_idx}
        self.records = [records[i] for i in idx_map[split]]

        print(
            f'[MultiModalKaggle] {split}: {len(self.records)} samples '
            f'({sum(r["diagnosis"] for r in self.records)} malignant, '
            f'{sum(int(r["survival_event"]) for r in self.records)} deceased)'
        )

    def __len__(self):
        return len(self.records)

    def __getitem__(self, idx):
        r = self.records[idx]
        img = Image.open(r['img_path']).convert('RGB')
        bag = _build_mil_bag(img, self.k_patches, self.global_tf, self.patch_tf, self.split)
        return {
            'image': bag,
            'tabular': torch.tensor(r['tabular'], dtype=torch.float32),
            'modality_id': torch.tensor(MODALITY_ULTRASOUND, dtype=torch.long),
            'has_image': torch.tensor(True, dtype=torch.bool),
            'has_tabular': torch.tensor(True, dtype=torch.bool),
            'diagnosis': torch.tensor(r['diagnosis'], dtype=torch.long),
            'has_diagnosis': torch.tensor(True, dtype=torch.bool),
            'survival_time': torch.tensor(r['survival_time'], dtype=torch.float32),
            'survival_event': torch.tensor(r['survival_event'], dtype=torch.float32),
            'has_survival': torch.tensor(True, dtype=torch.bool),
            'aux_targets': torch.tensor(r['aux_targets'], dtype=torch.float32),
            'has_aux_clinical': torch.tensor(True, dtype=torch.bool),
            'source': 'kaggle',
        }


class BreakHisDataset(Dataset):
    """
    7,909 H&E histopathology images across 4 magnifications (40X, 100X, 200X, 400X) from 81 patients.
    Uses STRICT PATIENT-DISJOINT stratified split (zero patient overlap between train/val/test).
    No survival or clinical labels -> tabular masked out (has_tabular=False), survival masked out.
    """

    MAGNIFICATIONS = ['40X', '100X', '200X', '400X']

    def __init__(
        self,
        breakhis_root: str,
        split: str = 'train',
        k_patches: int = 2,
        random_seed: int = 42,
        magnifications: list | None = None,
    ):
        self.split = split
        self.k_patches = k_patches
        self.global_tf, self.patch_tf = _make_bag_transforms(split)
        mags = magnifications or self.MAGNIFICATIONS

        records = []
        patient_label_map = {}

        for mag in mags:
            for cls_name, label in [('benign', 0), ('malignant', 1)]:
                img_dir = os.path.join(breakhis_root, 'classificacao_binaria', mag, cls_name)
                if not os.path.isdir(img_dir):
                    continue
                paths = sorted(
                    glob.glob(os.path.join(img_dir, '*.png'))
                    + glob.glob(os.path.join(img_dir, '*.jpg'))
                )
                for img_path in paths:
                    pid = extract_breakhis_patient_id(img_path)
                    patient_label_map[pid] = label
                    records.append({
                        'img_path': img_path,
                        'diagnosis': label,
                        'mag': mag,
                        'patient_id': pid,
                    })

        if not records:
            raise RuntimeError(f'No BreakHis images found in {breakhis_root}/classificacao_binaria/')

        # Strict patient-level split
        unique_pids = sorted(patient_label_map.keys())
        pid_labels = [patient_label_map[p] for p in unique_pids]
        tr_pids, tmp_pids = train_test_split(
            unique_pids, test_size=0.30, stratify=pid_labels, random_state=random_seed
        )
        tmp_labels = [patient_label_map[p] for p in tmp_pids]
        va_pids, te_pids = train_test_split(
            tmp_pids, test_size=0.50, stratify=tmp_labels, random_state=random_seed
        )

        # Hard invariant check: zero patient leakage
        s_tr, s_va, s_te = set(tr_pids), set(va_pids), set(te_pids)
        assert s_tr.isdisjoint(s_va) and s_tr.isdisjoint(s_te) and s_va.isdisjoint(s_te)

        selected_pids = {'train': s_tr, 'val': s_va, 'test': s_te}[split]
        self.records = [r for r in records if r['patient_id'] in selected_pids]
        self.unique_patients = len(selected_pids)

        self._zero_tabular = torch.zeros(10, dtype=torch.float32)
        self._zero_aux = torch.zeros(8, dtype=torch.float32)

        n_mal = sum(r['diagnosis'] for r in self.records)
        print(
            f'[BreakHis patient-disjoint] {split}: {len(self.records)} images from '
            f'{self.unique_patients} patients ({n_mal} malignant, {len(self.records) - n_mal} benign)'
        )

    def __len__(self):
        return len(self.records)

    def __getitem__(self, idx):
        r = self.records[idx]
        img = Image.open(r['img_path']).convert('RGB')
        bag = _build_mil_bag(img, self.k_patches, self.global_tf, self.patch_tf, self.split)
        return {
            'image': bag,
            'tabular': self._zero_tabular,
            'modality_id': torch.tensor(MODALITY_HISTOPATHOLOGY, dtype=torch.long),
            'has_image': torch.tensor(True, dtype=torch.bool),
            'has_tabular': torch.tensor(False, dtype=torch.bool),
            'diagnosis': torch.tensor(r['diagnosis'], dtype=torch.long),
            'has_diagnosis': torch.tensor(True, dtype=torch.bool),
            'survival_time': torch.tensor(0.0, dtype=torch.float32),
            'survival_event': torch.tensor(0.0, dtype=torch.float32),
            'has_survival': torch.tensor(False, dtype=torch.bool),
            'aux_targets': self._zero_aux,
            'has_aux_clinical': torch.tensor(False, dtype=torch.bool),
            'source': 'breakhis',
        }


class METABRICClinicalDataset(Dataset):
    """
    Real breast cancer survival + mutation cohort from Datasets/brca_metabric_clinical/.
    Excludes any patient IDs already present in MultiModalKaggleDataset to prevent leakage.
    Trains tabular branch + Cox Proportional Hazards prognosis head with real TP53/BRCA1 data.
    """

    def __init__(
        self,
        metabric_dir: str,
        exclude_patient_ids: set | None = None,
        split: str = 'train',
        k_patches: int = 2,
        random_seed: int = 42,
    ):
        self.k_patches = k_patches
        exclude_set = exclude_patient_ids or set()
        tp53_set, brca1_set = _load_metabric_mutations(metabric_dir)

        mp = pd.read_csv(os.path.join(metabric_dir, 'data_clinical_patient.txt'), sep='\t', comment='#')
        ms = pd.read_csv(os.path.join(metabric_dir, 'data_clinical_sample.txt'), sep='\t', comment='#')
        df = mp.merge(ms, on='PATIENT_ID', how='inner')
        df = df.dropna(subset=['OS_MONTHS', 'OS_STATUS', 'AGE_AT_DIAGNOSIS'])
        df = df[df['OS_MONTHS'] > 0]

        records = []
        for _, row in df.iterrows():
            pid = str(row['PATIENT_ID']).strip()
            if pid in exclude_set:
                continue

            subtype = str(row.get('THREEGENE', '')).lower()
            ki67_est = 36.0 if 'high prolif' in subtype else (14.0 if 'low prolif' in subtype else FEATURE_DEFAULTS['ki67'])

            tabular = {
                'age': _safe_float(row.get('AGE_AT_DIAGNOSIS'), FEATURE_DEFAULTS['age']),
                'tumor_size': _safe_float(row.get('TUMOR_SIZE'), FEATURE_DEFAULTS['tumor_size']),
                'lymph_nodes': _safe_float(row.get('LYMPH_NODES_EXAMINED_POSITIVE'), FEATURE_DEFAULTS['lymph_nodes']),
                'er_status': _binary_status(row.get('ER_STATUS'), 1.0),
                'pr_status': _binary_status(row.get('PR_STATUS'), 1.0),
                'her2_status': _binary_status(row.get('HER2_STATUS'), 0.0),
                'grade': _safe_float(row.get('GRADE'), 2.0),
                'ki67': ki67_est,
                'tp53_mutation': 1.0 if pid in tp53_set else 0.0,
                'brca1_mutation': 1.0 if pid in brca1_set else 0.0,
            }

            surv_time = max(_safe_float(row.get('OS_MONTHS'), 60.0), 0.1)
            surv_event = _parse_event_status(row.get('OS_STATUS'))

            records.append({
                'tabular': _normalize_tabular(tabular),
                'aux_targets': _aux_targets_from_raw(tabular),
                'survival_time': float(surv_time),
                'survival_event': float(surv_event),
                'patient_id': pid,
            })

        if not records:
            raise RuntimeError(f'No valid survival patients found in {metabric_dir}')

        events = [int(r['survival_event']) for r in records]
        train_idx, temp_idx = train_test_split(
            range(len(records)), test_size=0.30, stratify=events, random_state=random_seed
        )
        temp_events = [events[i] for i in temp_idx]
        val_idx, test_idx = train_test_split(
            temp_idx, test_size=0.50, stratify=temp_events, random_state=random_seed
        )

        idx_map = {'train': train_idx, 'val': val_idx, 'test': test_idx}
        self.records = [records[i] for i in idx_map[split]]

        # Dummy tensor never sent into ResNet because has_image=False
        self._zero_bag = torch.zeros((k_patches, 3, 224, 224), dtype=torch.float32)

        print(
            f'[METABRIC clinical] {split}: {len(self.records)} patients '
            f'({sum(int(r["survival_event"]) for r in self.records)} deceased, tabular-only survival)'
        )

    def __len__(self):
        return len(self.records)

    def __getitem__(self, idx):
        r = self.records[idx]
        return {
            'image': self._zero_bag,
            'tabular': torch.tensor(r['tabular'], dtype=torch.float32),
            'modality_id': torch.tensor(MODALITY_TABULAR_ONLY, dtype=torch.long),
            'has_image': torch.tensor(False, dtype=torch.bool),
            'has_tabular': torch.tensor(True, dtype=torch.bool),
            'diagnosis': torch.tensor(1, dtype=torch.long),
            'has_diagnosis': torch.tensor(False, dtype=torch.bool),  # No benign controls -> masked from diag loss
            'survival_time': torch.tensor(r['survival_time'], dtype=torch.float32),
            'survival_event': torch.tensor(r['survival_event'], dtype=torch.float32),
            'has_survival': torch.tensor(True, dtype=torch.bool),
            'aux_targets': torch.tensor(r['aux_targets'], dtype=torch.float32),
            'has_aux_clinical': torch.tensor(False, dtype=torch.bool),
            'source': 'metabric',
        }


def build_datasets(
    kaggle_root: str,
    breakhis_root: str,
    metabric_dir: str | None = None,
    split: str = 'train',
    k_patches: int = 2,
):
    """
    Build combined ConcatDataset and return (combined_dataset, component_dict).
    """
    datasets = []
    components = {}
    kaggle_pids = set()

    try:
        ds_k = MultiModalKaggleDataset(
            kaggle_root, metabric_dir=metabric_dir, split=split, k_patches=k_patches
        )
        datasets.append(ds_k)
        components['kaggle'] = ds_k
        kaggle_pids = ds_k.all_patient_ids
    except Exception as e:
        print(f'[WARNING] Could not load Kaggle dataset: {e}')

    try:
        ds_bh = BreakHisDataset(breakhis_root, split=split, k_patches=k_patches)
        datasets.append(ds_bh)
        components['breakhis'] = ds_bh
    except Exception as e:
        print(f'[WARNING] Could not load BreakHis dataset: {e}')

    if metabric_dir and os.path.isdir(metabric_dir):
        try:
            ds_mb = METABRICClinicalDataset(
                metabric_dir, exclude_patient_ids=kaggle_pids, split=split, k_patches=k_patches
            )
            datasets.append(ds_mb)
            components['metabric'] = ds_mb
        except Exception as e:
            print(f'[WARNING] Could not load METABRIC clinical dataset: {e}')

    if not datasets:
        raise RuntimeError('No datasets could be loaded. Verify dataset paths.')

    combined = ConcatDataset(datasets)
    print(f'[Combined] {split}: {len(combined)} total samples')
    return combined, components


# Safe alias for legacy scripts
TCGABRCADataset = BreakHisDataset
