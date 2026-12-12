from fastapi import APIRouter
import os
import torch

router = APIRouter(tags=['health'])


@router.get('/health')
async def health():
    from app.main import model
    version = getattr(model, 'MODEL_VERSION', '2.0.0') if model is not None else '2.0.0-demo'
    return {
        "status": "ok",
        "model_loaded": os.getenv("DEMO_MODE", "True").lower() == "false",
        "demo_mode": os.getenv("DEMO_MODE", "True").lower() == "true",
        "device": "cuda" if torch.cuda.is_available() else "cpu",
        "torch_version": torch.__version__,
        "version": version,
    }
