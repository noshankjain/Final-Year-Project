import cv2
import numpy as np
from PIL import Image
import torch
from torchvision import transforms


class WSIProcessor:
    IMAGENET_MEAN = [0.485, 0.456, 0.406]
    IMAGENET_STD = [0.229, 0.224, 0.225]

    def __init__(self, patch_size: int = 224, target_size: tuple = (224, 224)):
        self.patch_size = patch_size
        self.target_size = target_size
        self.transform = transforms.Compose([
            transforms.Resize(target_size),
            transforms.ToTensor(),
            transforms.Normalize(mean=self.IMAGENET_MEAN, std=self.IMAGENET_STD),
        ])

    def load_image(self, file_path: str) -> Image.Image:
        try:
            return Image.open(file_path).convert('RGB')
        except Exception as e:
            raise ValueError(f"Could not load image: {e}")

    @staticmethod
    def detect_image_modality(image: Image.Image) -> str:
        """
        Detect whether an uploaded image is H&E Histopathology (pink/purple stained)
        or grayscale Breast Ultrasound (BUS) using RGB channel spread.
        Empirically on BreakHis vs BUS: Ultrasound spread <= 2.0; H&E spread >= 5.9.
        Returns: 'histopathology' | 'ultrasound'
        """
        small = np.array(image.resize((64, 64)).convert('RGB'), dtype=np.float32)
        r, g, b = small[:, :, 0], small[:, :, 1], small[:, :, 2]

        # Exclude near-white glass slide border pixels
        non_white = ~((r > 235) & (g > 235) & (b > 235))
        if non_white.sum() == 0:
            return 'histopathology'

        mx = np.maximum(np.maximum(r, g), b)
        mn = np.minimum(np.minimum(r, g), b)
        spread = (mx - mn)[non_white]

        avg_spread = float(np.mean(spread))
        gray_ratio = float(np.mean(spread < 5.0))

        if avg_spread < 3.5 or gray_ratio > 0.85:
            return 'ultrasound'
        return 'histopathology'

    def detect_tissue_mask(self, image: Image.Image) -> np.ndarray:
        """Threshold stained foreground regions in histology slides."""
        img_cv = np.array(image)
        gray = cv2.cvtColor(img_cv, cv2.COLOR_RGB2GRAY)
        _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        mask = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        return mask

    def extract_patches(self, image: Image.Image, n_patches: int = 5, modality: str | None = None) -> list:
        """
        Extract up to `n_patches` informative patches from the image for MIL pooling:
          - For Histopathology: scores patches by tissue ratio & cellular texture variance.
          - For Ultrasound: always includes global resized view + highest-texture subregions.
        """
        if modality is None:
            modality = self.detect_image_modality(image)

        img_w, img_h = image.size
        global_patch = image.resize(self.target_size)

        if modality == 'ultrasound':
            # Ultrasound lesion context needs full field of view + central/high-contrast subcrops
            if min(img_w, img_h) < self.patch_size:
                return [global_patch]
            patches = [global_patch]
            crop_w = max(int(img_w * 0.65), self.patch_size)
            crop_h = max(int(img_h * 0.65), self.patch_size)
            cx, cy = img_w // 2, img_h // 2
            candidates = [
                (max(0, cx - crop_w // 2), max(0, cy - crop_h // 2),
                 min(img_w, cx + crop_w // 2), min(img_h, cy + crop_h // 2)),
                (0, 0, crop_w, crop_h),
                (img_w - crop_w, 0, img_w, crop_h),
                (0, img_h - crop_h, crop_w, img_h),
                (img_w - crop_w, img_h - crop_h, img_w, img_h),
            ]
            for box in candidates[: max(0, n_patches - 1)]:
                patches.append(image.crop(box).resize(self.target_size))
            return patches[:n_patches]

        # Histopathology multi-patch extraction
        if img_w <= self.patch_size or img_h <= self.patch_size:
            return [global_patch]

        mask = self.detect_tissue_mask(image)
        gray = np.array(image.convert('L'), dtype=np.float32)
        stride = max(self.patch_size // 2, min(img_w, img_h) // 4)
        scored = []

        for y in range(0, max(1, img_h - self.patch_size + 1), stride):
            for x in range(0, max(1, img_w - self.patch_size + 1), stride):
                patch_mask = mask[y:y + self.patch_size, x:x + self.patch_size]
                tissue_ratio = float(np.count_nonzero(patch_mask) / (self.patch_size ** 2))
                if tissue_ratio > 0.35:
                    # Combine tissue coverage + local structural contrast
                    patch_gray = gray[y:y + self.patch_size, x:x + self.patch_size]
                    score = tissue_ratio * (1.0 + float(np.std(patch_gray)) / 64.0)
                    patch = image.crop((x, y, x + self.patch_size, y + self.patch_size))
                    scored.append((score, patch))

        if not scored:
            # Fallback to 4 quadrants + global view
            hw, hh = img_w // 2, img_h // 2
            boxes = [
                (0, 0, img_w, img_h),
                (0, 0, hw, hh),
                (hw, 0, img_w, hh),
                (0, hh, hw, img_h),
                (hw, hh, img_w, img_h),
            ]
            return [image.crop(b).resize(self.target_size) for b in boxes[:n_patches]]

        scored.sort(key=lambda item: item[0], reverse=True)
        selected = [p.resize(self.target_size) for _, p in scored[:n_patches]]
        return selected

    def preprocess_patch(self, patch: Image.Image) -> torch.Tensor:
        tensor = self.transform(patch)
        return tensor.unsqueeze(0)

    def extract_mil_bag(
        self, image: Image.Image, n_patches: int = 5, modality: str | None = None
    ) -> tuple[torch.Tensor, list[Image.Image]]:
        """
        Returns:
          - bag_tensor of shape (1, K, 3, 224, 224)
          - list of K PIL images of size 224x224
        """
        patches = self.extract_patches(image, n_patches=n_patches, modality=modality)
        if not patches:
            patches = [image.resize(self.target_size)]
        tensors = [self.transform(p) for p in patches]
        bag = torch.stack(tensors, dim=0).unsqueeze(0)  # (1, K, 3, 224, 224)
        return bag, patches

    def get_representative_patch(self, image: Image.Image) -> tuple:
        patches = self.extract_patches(image, n_patches=1)
        patch = patches[0] if patches else image.resize(self.target_size)
        tensor = self.preprocess_patch(patch)
        return tensor, patch
