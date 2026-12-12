"""
Pure-PyTorch Grad-CAM++ Explainer (Chattopadhay et al., WACV 2018)
====================================================================
Does NOT depend on `captum` (which may not be installed in lightweight
environments). Computes second- and third-order gradient weighting on
ResNet50 `layer4` (model.image_branch.features[-1]) through the full
multimodal model. When MIL bags are provided, operates on the highest-
attention tissue patch.
"""

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image


class GradCAMPlusPlusExplainer:
    def __init__(self, model):
        self.model = model
        self.target_layer = model.image_branch.features[-1]

    def generate(
        self,
        image_tensor: torch.Tensor,
        tabular_tensor: torch.Tensor,
        target_class: int = 1,
        modality_id: torch.Tensor | None = None,
    ) -> np.ndarray:
        """
        Compute Grad-CAM++ spatial heatmap normalized to [0, 1] with shape (224, 224).
        Accepts either (1, 3, 224, 224) or a selected top-MIL patch tensor.
        """
        activations = {}
        gradients = {}

        def _fwd_hook(_module, _inp, output):
            activations['val'] = output

        def _bwd_hook(_module, _grad_in, grad_out):
            gradients['val'] = grad_out[0]

        h_fwd = self.target_layer.register_forward_hook(_fwd_hook)
        h_bwd = self.target_layer.register_full_backward_hook(_bwd_hook)

        was_training = self.model.training
        self.model.eval()
        try:
            inp_img = image_tensor.detach().clone().requires_grad_(True)
            tab_in = tabular_tensor.detach().clone()

            # Support both v2 (modality_id keyword) and legacy v1 signatures
            try:
                out = self.model(inp_img, tab_in, modality_id=modality_id)
            except TypeError:
                out = self.model(inp_img, tab_in)

            logits = out[0] if isinstance(out, tuple) else out['diagnosis_logits']
            score = logits[0, target_class]

            self.model.zero_grad()
            score.backward()

            act = activations['val'][0].detach()   # (C, H, W)
            grad = gradients['val'][0].detach()    # (C, H, W)

            # Grad-CAM++ closed-form pixel-wise weights
            grad_sq = grad.pow(2)
            grad_cb = grad.pow(3)
            global_sum = torch.sum(act * grad_cb, dim=(1, 2), keepdim=True)
            denom = 2.0 * grad_sq + global_sum + 1e-8
            alpha = torch.where(grad != 0, grad_sq / denom, torch.zeros_like(grad))
            weights = torch.sum(alpha * F.relu(grad), dim=(1, 2))  # (C,)

            cam = torch.sum(weights.view(-1, 1, 1) * act, dim=0)
            cam = F.relu(cam)

            cam_4d = cam.unsqueeze(0).unsqueeze(0)
            upsampled = F.interpolate(cam_4d, size=(224, 224), mode='bilinear', align_corners=False)
            heatmap = upsampled.squeeze().cpu().numpy()

            hmax = heatmap.max()
            if hmax > 1e-8:
                heatmap = (heatmap - heatmap.min()) / (hmax - heatmap.min() + 1e-8)
            else:
                heatmap = np.zeros((224, 224), dtype=np.float32)
            return heatmap.astype(np.float32)
        finally:
            h_fwd.remove()
            h_bwd.remove()
            if was_training:
                self.model.train()

    def overlay_on_image(self, original_pil: Image.Image, heatmap: np.ndarray, alpha: float = 0.42) -> Image.Image:
        """Blend Grad-CAM++ heatmap with the target image patch using JET colormap."""
        orig = np.array(original_pil.resize((224, 224)).convert('RGB'))
        heatmap_cv = np.uint8(255 * np.clip(heatmap, 0.0, 1.0))
        colormap = cv2.applyColorMap(heatmap_cv, cv2.COLORMAP_JET)
        colormap = cv2.cvtColor(colormap, cv2.COLOR_BGR2RGB)
        blended = cv2.addWeighted(orig, 1 - alpha, colormap, alpha, 0)
        return Image.fromarray(blended)


# Backward-compatible alias
GradCAMExplainer = GradCAMPlusPlusExplainer
