<div align="center">

# OncoSight (v2.0)
### Multimodal Explainable Deep Learning for Breast Cancer Diagnosis and Survival Prognosis

[![Python](https://img.shields.io/badge/Python-3.10+-blue?style=flat-square&logo=python)](https://python.org)
[![PyTorch](https://img.shields.io/badge/PyTorch-2.1+-red?style=flat-square&logo=pytorch)](https://pytorch.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.109+-green?style=flat-square&logo=fastapi)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-18-61dafb?style=flat-square&logo=react)](https://react.dev)
[![MongoDB](https://img.shields.io/badge/MongoDB-6.0+-47A248?style=flat-square&logo=mongodb)](https://mongodb.com)

**Multimodal (US + Clinical) AUC: 0.9527 | BreakHis Patient-Disjoint AUC: 0.9329 Val / 0.8672 Test | Survival C-Index: 0.6881 Val / 0.6448 Test**

[Overview](#overview) · [What Changed in v2.0](#what-changed-in-v20) · [Architecture](#architecture) · [Results & Benchmarks](#results--benchmarks) · [Quick Start](#quick-start) · [API Reference](#api-reference)

</div>

---

## Overview

**OncoSight** is a full-stack clinical decision support system that fuses **medical image analysis** (H&E histopathology slides or breast ultrasound scans) with **10 structured clinical/molecular biomarkers** to simultaneously predict:

1. **Tumor Diagnosis:** Benign vs. Malignant probability with 95% confidence bounds.
2. **5-Year Survival Prognosis:** Calibrated Cox Proportional Hazards log-risk and Breslow 5-year survival probability $S(60\text{m} \mid x)$.
3. **Full Multimodal Explainability (XAI):**
   - **Grad-CAM++** spatial heatmaps highlighting the cellular region driving the prediction (computed on the top-attended MIL patch).
   - **Dual SHAP** feature attributions explaining **both** Diagnosis ($P(\text{malignant})$) and Prognosis (Cox hazard risk) using real clinical cohort baselines and the patient's image embedding.
   - **Cross-Attention Modality Balance** visualizing exact visual vs. clinical attention weights.

---

## What Changed in v2.0

| Area | Legacy v1 Limitation | OncoSight v2.0 Upgrade |
|---|---|---|
| **BreakHis Splitting** | Image-level random split (40X only) -> `0.9886` pooled AUC inflated by same-patient patch overlap | **Strict patient-disjoint split** across all 4 magnifications (`40X–400X`, 81 patients -> 56 train / 12 val / 13 test; 0% patient leakage) |
| **Survival Prognosis** | Dummy `0.5` BreakHis labels + MSE loss + `1.0 - prog` score inversion bug | **Masked Cox Partial Likelihood Loss** on real survival patients (`METABRIC + Kaggle` right-censored `OS_MONTHS` & `OS_STATUS`, real `TP53`/`BRCA1` mutations) + **Breslow $S_0(60\text{m})$ calibration** |
| **Multi-Patch Slides** | Single `224×224` crop | **Gated Attention MIL (`ABMIL`)** extracting up to `5` tissue patches per scan and surfacing per-patch attention weights |
| **Imaging Domains** | Blindly mixed grayscale Ultrasound (`Kaggle`) with H&E slides (`BreakHis`) | **Explicit 3-domain conditioning** (`H&E Histopathology`, `Breast Ultrasound`, `Tabular-Only`) with empirical RGB spread auto-detection & UI selector |
| **Patient Mode** | Hand-written radiomics thresholds only | **Trained neural `AuxClinicalHead`** on ResNet50 embeddings + radiomic fallback/Ki-67 enrichment |
| **Explainability** | `captum` Grad-CAM (broken without optional wheel) + dummy-image single SHAP | **Pure-PyTorch Grad-CAM++** + **real image-conditioned Dual SHAP** (Diagnosis + Prognosis) + **Cross-Attention modality weights** |

---

## Architecture

```
┌──────────────────────────────────────────────────────────┐
│               React Frontend  (port 5173)                │
│  Modality Auto-Detect · Clinician/Patient Modes · XAI UI │
└──────────────────────┬───────────────────────────────────┘
                       │ REST API
┌──────────────────────▼───────────────────────────────────┐
│             Express.js Backend  (port 5000)              │
│     JWT Auth · RBAC · MongoDB · Case & Audit Lifecycle   │
└──────────────┬───────────────────────┬───────────────────┘
               │ Mongoose ODM          │ Axios (internal HTTP)
   ┌───────────▼──────────┐   ┌────────▼──────────────────┐
   │  MongoDB (port 27017)│   │  FastAPI ML  (port 8000)  │
   │  Users · Cases       │   │  ResNet50 + ABMIL         │
   │  InferenceResults    │   │  MLP + Domain Cross-Attn  │
   └──────────────────────┘   │  Cox PH + Grad-CAM++ SHAP │
                              └───────────────────────────┘
```

### ML Model Pipeline (`ml_service/app/models/multimodal.py`)

```
Image Bag (1..K × 224×224) + Domain ID          10 Clinical Biomarkers
         │                                                │
  ┌──────▼───────────┐                           ┌────────▼────────┐
  │ ResNet50 (0..6   │                           │   Tabular MLP   │
  │ frozen) + ABMIL  │───► AuxClinicalHead       │  10→256→128→64  │
  │ Gated Pooling    │     (8 biomarkers for     │  BatchNorm+Drop │
  └──────┬───────────┘      Patient Mode)        └────────┬────────┘
         │ 512-dim bag embedding                          │ 64-dim
         └───────────────┬────────────────────────────────┘
                         │
              ┌──────────▼────────────┐
              │ Bidirectional Cross-  │
              │ Attention + Domain    │───► Modality Weights [img, clin]
              │ Gate (4 heads, 128d)  │
              └─────┬────────────┬────┘
                    │            │ (with clinical skip residual)
           ┌────────▼──┐    ┌────▼──────────────┐
           │ Diagnosis │    │  Cox PH Prognosis │
           │ Softmax   │    │  Log-Risk →       │
           │ (2 class) │    │  Breslow S(60m)   │
           └───────────┘    └───────────────────┘
```

---

## Model Details

### Datasets Integrated (Patient-Disjoint)

| Dataset | Samples | Modalities | Labels Used |
|---|---|---|---|
| **BreakHis (40X, 100X, 200X, 400X)** | 7,909 images (81 patients: 56 train / 12 val / 13 test) | H&E Histopathology | Benign vs. Malignant diagnosis (survival & clinical masked) |
| **Multi-Modal Breast Cancer (Kaggle)** | 780 patients (546 train / 117 val / 117 test) | Breast Ultrasound + METABRIC clinical + `TP53`/`BRCA1` | Diagnosis, censored `OS_MONTHS`/`OS_STATUS`, Aux Biomarkers |
| **METABRIC Clinical Cohort** | 1,200 non-overlapping patients (840 train / 180 val / 180 test) | 10 standardized biomarkers + `TP53`/`BRCA1` mutations | Right-censored Cox survival (`OS_MONTHS` & `OS_STATUS`) |

### Clinical Input Features (10 Biomarkers)

| Feature | Type | Clinical Meaning | Source |
|---|---|---|---|
| `age` | Continuous (years) | Patient age at diagnosis | User / Patient |
| `tumor_size` | Continuous (mm) | Maximum tumor diameter | Clinician / `AuxClinicalHead` |
| `lymph_nodes` | Integer | Positive lymph nodes examined | Clinician / `AuxClinicalHead` |
| `er_status` | Binary (0/1) | Estrogen receptor status | Clinician / `AuxClinicalHead` |
| `pr_status` | Binary (0/1) | Progesterone receptor status | Clinician / `AuxClinicalHead` |
| `her2_status` | Binary (0/1) | HER2/neu receptor status | Clinician / `AuxClinicalHead` |
| `grade` | Ordinal (1/2/3) | Histologic neoplasm grade | Clinician / `AuxClinicalHead` |
| `ki67` | Continuous (%) | Proliferation index | Clinician / Grade + Radiomics |
| `tp53_mutation` | Binary (0/1) | TP53 somatic mutation (METABRIC MAF) | Clinician / `AuxClinicalHead` |
| `brca1_mutation` | Binary (0/1) | BRCA1 somatic mutation (METABRIC MAF) | Clinician / `AuxClinicalHead` |

### Training Loss & Calibration

- **Diagnosis Loss:** `CrossEntropyLoss` over `has_diagnosis=True` (with 15% modality dropout on paired bimodal rows and `WeightedRandomSampler`).
- **Survival Loss:** Masked **Cox Partial Likelihood Loss** (`weight = 0.35`) over `has_survival=True` (`Kaggle + METABRIC`, handling `LIVING` right-censored vs `DECEASED` events natively).
- **Auxiliary Biomarker Loss:** Masked `BCEWithLogitsLoss + SmoothL1Loss` (`weight = 0.25`) on `AuxClinicalHead` for Patient Mode.
- **5-Year Survival Calibration:** **Breslow Baseline Survival Estimator** $S_0(60\text{m}) = 0.8195$ maps predicted Cox log-risk to calibrated $[0.01, 0.99]$ 5-year survival probability alongside a `[0, 1]` hazard risk score.

---

## Results & Benchmarks

### OncoSight v2.0 Honest Patient-Disjoint Evaluation (`best_epoch = 8`, `K = 4` MIL test)

| Evaluation Cohort | Split / Protocol | N | AUC | Accuracy | F1 Score | C-Index |
|---|---|---|---|---|---|---|
| **Kaggle Multimodal (US + Clinical)** | Patient-disjoint Test | 117 | **0.9527** | **90.60%** | **0.8197** | Included below |
| **BreakHis H&E (40X–400X)** | Patient-disjoint Val (12 unseen patients) | 1,072 | **0.9329** | **87.72%** *(89.99% Ep 9)* | **0.9072** *(0.9250 Ep 9)* | — |
| **BreakHis H&E (40X–400X)** | Patient-disjoint Test (13 unseen patients) | 1,346 | **0.8672** *(`0.8747` K=1)* | **73.48%** | **0.7959** | — |
| **Combined Diagnosis Test** | Pooled Held-Out Test | 1,463 | **0.8750** | **74.85%** | **0.7967** | — |
| **Survival Prognosis (METABRIC + Kaggle)** | Censored Cox PH (Val Peak / Val Ep8 / Test) | 297 test | — | — | — | **0.7021** / **0.6881** / **0.6448** |

> **Clinical Survival Sanity Check (`Multimodal Best`):** Holding the tissue image fixed and switching clinical parameters from a Low-Risk Stage I profile (ER+/PR+/HER2−, Grade 1, 12mm, 0 nodes) to a High-Risk Stage III profile (ER−/PR−/HER2+, Grade 3, 58mm, 11 nodes, TP53+/BRCA1+) shifts predicted **5-year survival from `94.6%` (`risk=0.141`) down to `23.6%` (`risk=0.942`)**, while Cross-Attention dynamically shifts clinical weight from **`26%` to `62.5%`**.

> *(Note on Legacy v1: `weights/legacy_v1.pth` achieved `0.9886` pooled AUC / `0.9688` Acc on `40X`-only BreakHis under an image-level split, and `0.9134` on Kaggle Multimodal, with uncalibrated MSE survival. Patient-disjoint splitting across all magnifications in v2.0 removes same-patient leakage and reports true generalization across unseen patients.)*

### Comparison with Existing Research & Clinical Systems

| System / Paper | Modality | Task | Reported Benchmark | End-to-End XAI + Clinical App |
|---|---|---|---|---|
| **Lunit INSIGHT MMG** *(BreastScreen Norway, 2024)* | 2D Mammography | Screening Cancer Detection | AUC **0.93** overall (**0.97** screen-detected) | Radiology screening product |
| **Paige Breast** *(AJSP Validation, 2024)* | H&E WSI | Carcinoma & Lymph Node Detection | AUC **0.97 – 0.99** | Commercial pathology suite |
| **NHS PREDICT v4.0** *(UK Clinical Tool)* | Tabular Clinical | 5/10/15-yr Breast Cancer Survival | AUC **0.735** (ER−) / **0.794** (ER+) | Web calculator (no imaging) |
| **Rashedi et al. (2026)** *(Base Paper)* | US + Mammo + Clinical | Binary Classification | Test AUC **0.91** (`CUF-MT`), CV **0.992** (`AMW-CNN`) | Research prototype (no Cox prognosis) |
| **Han et al. (2024)** *(Clinical Breast Cancer)* | US + Mammo + Clinical | Disease-Free Survival | Test AUC **0.739** | Retrospective nomogram |
| **DeepSurv** *(Katzman et al., 2018)* | Clinical + Genomics | Survival Prognosis (METABRIC) | **0.654 C-index** | Unimodal hazard network |
| **Peta & Koppu (2024)** *(ESAE-Net)* | H&E BreakHis | Classification + XAI | AUC **0.970**, Acc **95.68%** | Unimodal image-only |
| **OncoSight v2.0 (Ours)** | **H&E / US + 10 Biomarkers** | **Simultaneous Diagnosis + Cox Survival + Patient Imputation** | **US+Clin AUC 0.9527 \| BH Val 0.9329 / Test 0.8672 \| Survival C-Index 0.6448–0.7021** | **Full MERN+FastAPI App + Grad-CAM++ & Dual SHAP + MIL + Cross-Attention** |

---

## Quick Start

### Prerequisites

| Tool | Version | Link |
|---|---|---|
| Node.js | >= 18 | [nodejs.org](https://nodejs.org) |
| Python | >= 3.10 | [python.org](https://python.org) |
| MongoDB | >= 6.0 | [mongodb.com](https://www.mongodb.com/try/download/community) |
| Git | any | [git-scm.com](https://git-scm.com) |

### 1. Clone & Install

```bash
git clone https://github.com/noshankjain/Final-Year-Project.git
cd Final-Year-Project
```

### 2. ML Service (FastAPI + PyTorch)

```bash
cd ml_service
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

> Trained `.pth` checkpoints (~99 MB) are gitignored; if `weights/multimodal_best.pth` is absent, the service automatically starts in deterministic **`DEMO_MODE`** while keeping full API, UI, and Grad-CAM/SHAP pipeline workflows functional.

### 3. Backend (Express.js + MongoDB)

```bash
# Seed default roles once MongoDB is running:
mongosh cancer_diagnosis < database/mongo_init.js

cd backend
npm install
cp .env.example .env
npm run dev
```

### 4. Frontend (React + Vite)

```bash
cd frontend
npm install
npm run dev
```

Open **http://localhost:5173** (or run **`START_PROJECT.bat`** on Windows).

### Demo Credentials

| Role | Email | Password | Permissions |
|---|---|---|---|
| **Admin** | `admin@hospital.com` | `admin123` | Full access — manage users, delete cases, inspect all results |
| **Physician** | `dr.smith@hospital.com` | `physician123` | Submit cases, run AI inference, view own patient results |
| **Auditor** | `auditor@hospital.com` | `auditor123` | Read-only audit across all completed cases |

---

## Training & Evaluation

Place datasets under `Datasets/`:
- `Datasets/BreakHis - Breast Cancer Histopathological Database/dataset_cancer_v1/`
- `Datasets/Multi-Modal Breast Cancer Dataset(kaggle)/dataset/`
- `Datasets/brca_metabric_clinical/` (`data_clinical_patient.txt`, `data_clinical_sample.txt`, `data_mutations.txt`)

```bash
cd ml_service

# Train v2 model (patient-disjoint BreakHis + Kaggle + METABRIC Cox survival)
python -m training.train_real

# Evaluate checkpoint (generates weights/evaluation_results.json + confusion_matrix.png)
python -m training.evaluate --k_patches 4
```

---

## API Reference

### Backend (`http://localhost:5000`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/api/auth/login` | Public | Authenticate user, return JWT |
| `POST` | `/api/cases` | Physician / Admin | Upload scan (`wsiFile`), optional `imageModality` (`auto` \| `histopathology` \| `ultrasound`), and `clinicalData` JSON |
| `GET` | `/api/cases` | All roles | List paginated cases |
| `GET` | `/api/cases/:id` | All roles | Fetch case details + inference result |
| `DELETE` | `/api/cases/:id` | Admin | Delete case & results |
| `POST` | `/api/cases/:id/analyze` | Physician / Admin | Trigger async FastAPI multimodal inference |
| `GET` | `/api/cases/:id/results` | All roles | Retrieve diagnosis, calibrated 5-yr survival, Grad-CAM++, Dual SHAP & attention weights |

### ML Microservice (`http://localhost:8000`)

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/v1/predict` | Multipart: `wsi_file` + `clinical_data` JSON + optional `image_modality` -> returns `diagnosis`, `confidence` + CI, `prognosis_score`, `survival_probability`, `gradcam_image_path`, `shap_values`, `prognosis_shap_values`, `attention_weights`, `patch_count`, `xai_method` |
| `GET` | `/health` | Service status, loaded model version, device, and demo mode flag |

---

## Base Paper

> **Rashedi, S., Rashedi, A., Otroshi Shahreza, B., Tabatabaeian, M., & Abedi, I. (2026).**
> *Multimodal deep learning frameworks for breast cancer detection using ultrasound, mammography, and clinical data.*
> *Informatics in Medicine Unlocked* (ScienceDirect). [ScienceDirect Article](https://www.sciencedirect.com/science/article/pii/S2352914826000316)

---

<div align="center">

**Research & Educational Prototype — Not intended to replace clinical judgement or biopsy pathology.**

</div>
