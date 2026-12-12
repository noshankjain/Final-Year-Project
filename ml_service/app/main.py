"""
FastAPI application entry point — OncoSight v2.0.
Loads trained v2 multimodal model bundle (weights + Breslow survival calibration)
at startup and exports `model` + `breslow_stats` for use in routers.
"""

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import logging
import os
from typing import Optional
import torch
from dotenv import load_dotenv

load_dotenv()

from app.routers import health, predict

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="OncoSight Multi-Modal Breast Cancer AI API",
    version="2.0.0",
    description="Multimodal breast cancer diagnosis and Cox survival prognosis using ResNet50 MIL + Tabular MLP + Cross-Attention + Grad-CAM++ + SHAP.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5000", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content={"detail": str(exc)})


os.makedirs(os.getenv("UPLOAD_DIR", "./uploads"), exist_ok=True)
app.mount("/uploads", StaticFiles(directory=os.getenv("UPLOAD_DIR", "./uploads")), name="uploads")

app.include_router(predict.router, prefix="/api/v1")
app.include_router(health.router)

# Module-level model + Breslow calibration exported to routers
model: Optional[object] = None
breslow_stats: dict = {"s0_60": 0.78, "risk_center": 0.0, "risk_std": 1.0}


@app.on_event("startup")
async def startup_event():
    global model, breslow_stats
    weights_path = os.getenv("MODEL_WEIGHTS_PATH", "./weights/multimodal_best.pth")

    if not os.path.exists(weights_path):
        logger.warning(f"Model weights not found at '{weights_path}'. Starting in DEMO_MODE.")
        os.environ["DEMO_MODE"] = "True"
        return

    try:
        from app.models.multimodal import MultiModalCancerModel

        ckpt = torch.load(weights_path, map_location=torch.device("cpu"))
        _model = MultiModalCancerModel(pretrained_backbone=False)

        if isinstance(ckpt, dict) and "model_state_dict" in ckpt:
            _model.load_state_dict(ckpt["model_state_dict"])
            if isinstance(ckpt.get("breslow"), dict):
                breslow_stats = ckpt["breslow"]
        else:
            _model.load_state_dict(ckpt)

        _model.eval()
        model = _model
        os.environ["DEMO_MODE"] = "False"
        logger.info(f"** OncoSight Model v{_model.MODEL_VERSION} loaded from '{weights_path}' — DEMO_MODE = False **")
        logger.info(f"   Breslow baseline S0(60m): {breslow_stats.get('s0_60')}")
    except Exception as e:
        logger.error(f"Failed to load model weights: {e}")
        logger.warning("Falling back to DEMO_MODE = True")
        os.environ["DEMO_MODE"] = "True"
