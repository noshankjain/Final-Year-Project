import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import resnet50, ResNet50_Weights


class GatedAttentionMIL(nn.Module):
    """
    Attention-based Multiple Instance Learning (Ilse et al., ICML 2018).
    Computes gated attention weights over K patch embeddings (B, K, D) -> (B, D), (B, K).
    """

    def __init__(self, embed_dim: int = 512, attn_dim: int = 128):
        super().__init__()
        self.attention_V = nn.Sequential(nn.Linear(embed_dim, attn_dim), nn.Tanh())
        self.attention_U = nn.Sequential(nn.Linear(embed_dim, attn_dim), nn.Sigmoid())
        self.attention_w = nn.Linear(attn_dim, 1)

    def forward(self, patch_embeddings: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        v = self.attention_V(patch_embeddings)
        u = self.attention_U(patch_embeddings)
        scores = self.attention_w(v * u).squeeze(-1)  # (B, K)
        weights = F.softmax(scores, dim=1)            # (B, K)
        bag_emb = torch.bmm(weights.unsqueeze(1), patch_embeddings).squeeze(1)  # (B, D)
        return bag_emb, weights


class ImageFeatureExtractor(nn.Module):
    """
    ResNet50 transfer-learning vision backbone + Gated Attention MIL pooling.
    Supports both single patches (B, 3, 224, 224) and multi-patch bags (B, K, 3, 224, 224).
    Note: self.features[-1] is always ResNet50 layer4 for Grad-CAM++ targeting.
    """

    def __init__(self, pretrained: bool = True):
        super().__init__()
        weights = ResNet50_Weights.DEFAULT if pretrained else None
        resnet = resnet50(weights=weights)

        # Freeze first 7 children (stem through layer3) for transfer-learning stability
        for child in list(resnet.children())[:7]:
            for param in child.parameters():
                param.requires_grad = False

        self.features = nn.Sequential(*list(resnet.children())[:-2])
        self.pool = nn.AdaptiveAvgPool2d((1, 1))
        self.flatten = nn.Flatten()
        self.fc = nn.Sequential(
            nn.Linear(2048, 512),
            nn.ReLU(),
            nn.Dropout(0.3),
        )
        self.mil_pool = GatedAttentionMIL(embed_dim=512, attn_dim=128)

    def train(self, mode: bool = True):
        """Keep frozen early BatchNorm layers in eval() mode even during training."""
        super().train(mode)
        for child in list(self.features.children())[:7]:
            child.eval()
        return self

    def encode_patches(self, x: torch.Tensor) -> torch.Tensor:
        """Encode flattened patch batch (N, 3, 224, 224) -> (N, 512)."""
        feats = self.features(x)
        pooled = self.flatten(self.pool(feats))
        return self.fc(pooled)

    def forward_with_attention(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """
        Accepts:
          - (B, 3, H, W): single image/patch -> weights of ones (B, 1)
          - (B, K, 3, H, W): bag of K patches -> MIL weighted sum + (B, K) attention weights
        """
        if x.dim() == 4:
            emb = self.encode_patches(x)
            weights = torch.ones((x.size(0), 1), device=x.device, dtype=emb.dtype)
            return emb, weights

        if x.dim() == 5:
            b, k, c, h, w = x.shape
            flat = x.view(b * k, c, h, w)
            patch_embs = self.encode_patches(flat).view(b, k, -1)
            return self.mil_pool(patch_embs)

        raise ValueError(f"Expected 4D or 5D image tensor, got shape {tuple(x.shape)}")

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        bag_emb, _ = self.forward_with_attention(x)
        return bag_emb
