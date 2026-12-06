"""SynPASS（パノラマ）で SegFormer-B0 を学習し、road/vehicle を出せるモデルを作る。

Kaggle script kernel。出力: /kaggle/working/out（model.safetensors + config）。
"""
import glob, json, os, subprocess, sys, time
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from torch.utils.data import DataLoader, Dataset
from transformers import SegformerForSemanticSegmentation, SegformerImageProcessor

WORK = "/kaggle/working"
ROOT = f"{WORK}/synpass"
OUT = f"{WORK}/out"
ROAD_ID = 6
VEHICLE_ID = 9
IMAGE_SIZE = (256, 512)  # (H, W) equirect 2:1
BATCH = 4
EPOCHS = 2
LR = 6e-5


def prepare() -> None:
    os.makedirs(OUT, exist_ok=True)
    if os.path.isdir(f"{ROOT}/img"):
        return
    from huggingface_hub import hf_hub_download
    archive = hf_hub_download(
        "InSAI-Lab/SynPASS", "SynPASS.tar.gz", repo_type="dataset", local_dir=WORK
    )
    print("archive", archive, os.path.getsize(archive) / 1e9, "GB", flush=True)
    os.makedirs(ROOT, exist_ok=True)
    # 晴れの train/val だけ展開（ディスク節約）
    subprocess.run(
        ["tar", "-xzf", archive, "-C", ROOT, "--wildcards", "*img/sun/*", "*semantic/sun/*"],
        check=True,
    )
    print("extracted", flush=True)


class SynPass(Dataset):
    def __init__(self, split: str):
        self.images = sorted(glob.glob(f"{ROOT}/img/sun/{split}/**/*.jpg", recursive=True))
        self.masks = sorted(glob.glob(f"{ROOT}/semantic/sun/{split}/**/*_trainID.png", recursive=True))
        assert len(self.images) == len(self.masks) and self.images, (len(self.images), len(self.masks))
        first = np.array(Image.open(self.masks[0]))
        self.shift = int(first.max()) >= 22 or 255 in np.unique(first)
        print("split", split, len(self.images), "mask max", int(first.max()), "shift", self.shift, flush=True)

    def __len__(self):
        return len(self.images)

    def __getitem__(self, index):
        image = Image.open(self.images[index]).convert("RGB").resize(
            (IMAGE_SIZE[1], IMAGE_SIZE[0]), Image.BILINEAR
        )
        mask = np.array(
            Image.open(self.masks[index]).resize(
                (IMAGE_SIZE[1], IMAGE_SIZE[0]), Image.NEAREST
            )
        ).astype(np.int64)
        if self.shift:
            mapped = np.full_like(mask, 255)
            valid = mask < 255
            mapped[valid] = np.clip(mask[valid] - 1, -1, 21)
            mapped[mapped < 0] = 255
            mask = mapped
        mask[(mask < 0) | (mask > 21)] = 255
        pixels = np.asarray(image, dtype=np.float32) / 255.0
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        pixels = (pixels - mean) / std
        return torch.from_numpy(pixels).permute(2, 0, 1), torch.from_numpy(mask)


def main() -> int:
    prepare()
    train = SynPass("train")
    val = SynPass("val")
    processor = SegformerImageProcessor(do_resize=False, do_normalize=False, do_rescale=False)
    model = SegformerForSemanticSegmentation.from_pretrained(
        "nvidia/segformer-b0-finetuned-ade-512-512",
        num_labels=22,
        ignore_mismatched_sizes=True,
    )
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model.to(device)
    print("device", device, torch.cuda.get_device_name(0) if device == "cuda" else "", flush=True)

    loader = DataLoader(train, batch_size=BATCH, shuffle=True, num_workers=2, drop_last=True)
    optimizer = torch.optim.AdamW(model.parameters(), lr=LR)
    steps = len(loader) * EPOCHS
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, steps))

    step = 0
    for epoch in range(EPOCHS):
        model.train()
        total = 0.0
        for pixels, labels in loader:
            pixels = pixels.to(device)
            labels = labels.to(device)
            logits = model(pixel_values=pixels).logits
            logits = F.interpolate(
                logits, size=labels.shape[-2:], mode="bilinear", align_corners=False
            )
            loss = F.cross_entropy(logits, labels, ignore_index=255)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            scheduler.step()
            total += float(loss)
            step += 1
            if step % 50 == 0:
                print(f"step {step}/{steps} loss {total/50:.4f}", flush=True)
                total = 0.0

    model.save_pretrained(OUT)
    processor.save_pretrained(OUT)
    # val で road/vehicle の IoU を確認
    model.eval()
    loader_val = DataLoader(val, batch_size=BATCH, num_workers=2)
    inter = {ROAD_ID: 0, VEHICLE_ID: 0}
    union = {ROAD_ID: 0, VEHICLE_ID: 0}
    with torch.no_grad():
        for pixels, labels in loader_val:
            logits = model(pixel_values=pixels.to(device)).logits
            logits = F.interpolate(logits, size=labels.shape[-2:], mode="bilinear", align_corners=False)
            pred = logits.argmax(1).cpu()
            for cls in (ROAD_ID, VEHICLE_ID):
                p = pred == cls
                t = labels == cls
                inter[cls] += int((p & t).sum())
                union[cls] += int((p | t).sum())
    for cls in (ROAD_ID, VEHICLE_ID):
        print(f"class {cls} IoU {inter[cls]/max(1,union[cls]):.3f}", flush=True)
    print("saved", OUT, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
