import torch
import torch.nn as nn


class TabularFeatureExtractor(nn.Module):
    """
    3-layer MLP encoding 10 standardized clinical/molecular biomarkers -> 64-dim embedding.
    """

    def __init__(self, in_features: int = 10):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(in_features, 256),
            nn.BatchNorm1d(256),
            nn.ReLU(),
            nn.Dropout(0.3),
            nn.Linear(256, 128),
            nn.BatchNorm1d(128),
            nn.ReLU(),
            nn.Dropout(0.3),
            nn.Linear(128, 64),
            nn.ReLU(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.mlp(x)
