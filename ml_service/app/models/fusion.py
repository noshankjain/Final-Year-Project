import torch
import torch.nn as nn


# Explicit domain identifiers so Histopathology, Ultrasound, and Tabular-only data are separated cleanly
MODALITY_HISTOPATHOLOGY = 0
MODALITY_ULTRASOUND = 1
MODALITY_TABULAR_ONLY = 2


class CrossAttentionFusion(nn.Module):
    """
    Modality-aware bidirectional Cross-Attention fusion over [image_token, clinical_token].

    Unlike single-key attention (which trivially yields weight 1.0), attending over the
    2-token sequence [visual_token, tabular_token] with key-padding masks produces genuine,
    interpretable modality attention weights (image_weight vs clinical_weight) and gracefully
    handles missing image or missing tabular inputs without corrupting predictions.
    """

    def __init__(self, image_dim: int = 512, tabular_dim: int = 64, hidden_dim: int = 128):
        super().__init__()
        self.image_proj = nn.Linear(image_dim, hidden_dim)
        self.tabular_proj = nn.Linear(tabular_dim, hidden_dim)
        self.modality_embed = nn.Embedding(3, hidden_dim)  # 0=H&E, 1=Ultrasound, 2=TabularOnly

        self.attention = nn.MultiheadAttention(
            embed_dim=hidden_dim, num_heads=4, dropout=0.1, batch_first=True
        )
        self.norm1 = nn.LayerNorm(hidden_dim)
        self.gate = nn.Sequential(
            nn.Linear(hidden_dim * 2, hidden_dim),
            nn.Sigmoid(),
        )
        self.out_proj = nn.Sequential(
            nn.Linear(hidden_dim * 2, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.ReLU(),
        )

    def forward(
        self,
        img_emb: torch.Tensor,
        tab_emb: torch.Tensor,
        modality_id: torch.Tensor | None = None,
        has_image: torch.Tensor | None = None,
        has_tabular: torch.Tensor | None = None,
        return_weights: bool = False,
    ):
        b = img_emb.size(0)
        device = img_emb.device

        if modality_id is None:
            modality_id = torch.zeros(b, dtype=torch.long, device=device)
        if has_image is None:
            has_image = torch.ones(b, dtype=torch.bool, device=device)
        if has_tabular is None:
            has_tabular = torch.ones(b, dtype=torch.bool, device=device)

        has_image_b = has_image.bool()
        has_tabular_b = has_tabular.bool()

        # Project both branches into shared 128-dim space; zero out absent branch explicitly
        img_proj = self.image_proj(img_emb) * has_image_b.float().unsqueeze(-1)
        img_proj = img_proj + self.modality_embed(modality_id.long())
        tab_proj = self.tabular_proj(tab_emb) * has_tabular_b.float().unsqueeze(-1)

        # Sequence of 2 modality tokens: [token_0 = image+domain, token_1 = clinical]
        tokens = torch.stack([img_proj, tab_proj], dim=1)  # (B, 2, 128)

        # Mask out absent modality tokens (ensure at least one token remains unmasked)
        pad_mask = torch.stack([~has_image_b, ~has_tabular_b], dim=1)  # True = ignored
        both_masked = pad_mask.all(dim=1)
        if both_masked.any():
            pad_mask = pad_mask.clone()
            pad_mask[both_masked, 0] = False

        attended, attn_matrix = self.attention(
            tokens, tokens, tokens, key_padding_mask=pad_mask, average_attn_weights=True
        )
        # attn_matrix: (B, 2, 2) -> summarize average attention received by [image, clinical]
        modality_weights = attn_matrix.mean(dim=1)  # (B, 2) summing to 1.0

        attended_norm = self.norm1(attended + tokens)
        img_ctx = attended_norm[:, 0, :]
        tab_ctx = attended_norm[:, 1, :]

        # Gated fusion combines visual & clinical streams smoothly
        combined = torch.cat([img_ctx, tab_ctx], dim=-1)
        g = self.gate(combined)
        fused = self.out_proj(torch.cat([img_ctx * g + img_proj * (1 - g), tab_ctx], dim=-1))

        if return_weights:
            return fused, modality_weights, tab_proj
        return fused
