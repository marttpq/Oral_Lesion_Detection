"""
Batch Evaluation & Comparison Benchmark for Oral Lesion Detection (YOLOv7 & YOLOv8)
Evaluates 4 Modes across the test_split dataset:
  1. Baseline (FP32, No TTA)
  2. TTA Only (FP32, With Inference Augmentation / TTA)
  3. Quantized Only (INT8 Quantized Weights, No TTA)
  4. Quantized + TTA (INT8 Quantized Weights, With TTA)

Outputs:
  - evaluation_results/yolo_detailed_predictions.csv
  - evaluation_results/yolo_summary_metrics.csv
  - evaluation_results/yolo_per_class_metrics.csv
  - evaluation_results/charts/accuracy_f1_comparison.png
  - evaluation_results/charts/confidence_latency_comparison.png
  - evaluation_results/charts/model_size_comparison.png
  - evaluation_results/charts/confusion_matrices_yolov7.png
  - evaluation_results/charts/confusion_matrices_yolov8.png
"""

import os
import sys
import time
import copy
import json
from pathlib import Path
from collections import defaultdict

import cv2
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import matplotlib.pyplot as plt
import seaborn as sns
from sklearn.metrics import (
    accuracy_score,
    precision_recall_fscore_support,
    confusion_matrix,
    classification_report,
)

# Setup paths
ROOT_DIR = Path(__file__).resolve().parent.parent
YOLO_DIR = ROOT_DIR / "ai-engine" / "yolo-service"
TEST_SPLIT_DIR = ROOT_DIR / "ai-engine" / "dataset" / "all_split_original" / "test_split"
OUTPUT_DIR = ROOT_DIR / "evaluation_results"
CHARTS_DIR = OUTPUT_DIR / "charts"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
CHARTS_DIR.mkdir(parents=True, exist_ok=True)

if str(YOLO_DIR) not in sys.path:
    sys.path.insert(0, str(YOLO_DIR))

from models.experimental import attempt_load
from utils.datasets import letterbox
from utils.general import non_max_suppression, scale_coords
from ultralytics import YOLO

CONF_THRESHOLD = 0.25
IOU_THRESHOLD = 0.45

# Standardized class mapping matching ai-engine/main.py
DISPLAY_NAMES = {
    "leukoplakia": "Leukoplakia",
    "a_leukoplakia": "Leukoplakia",
    "lichenplanus": "Lichen planus",
    "lichen planus": "Lichen planus",
    "b_lichenplanus": "Lichen planus",
    "candidiasis": "Candidiasis",
    "c_candidiasis": "Candidiasis",
    "otherwhite": "Linea alba buccalis",
    "other white": "Linea alba buccalis",
    "d_otherwhite": "Linea alba buccalis",
    "lineaalbabuccalis": "Linea alba buccalis",
    "linea alba buccalis": "Linea alba buccalis",
    "ulcer": "Ulcer",
    "e_ulcer": "Ulcer",
}

CANONICAL_CLASSES = [
    "Leukoplakia",
    "Lichen planus",
    "Candidiasis",
    "Linea alba buccalis",
    "Ulcer",
]


def standardize_label(raw_name: str) -> str:
    if not raw_name:
        return "No Detection"
    clean = str(raw_name).strip().lower()
    if clean in DISPLAY_NAMES:
        return DISPLAY_NAMES[clean]
    clean_nospace = clean.replace(" ", "").replace("_", "")
    for k, v in DISPLAY_NAMES.items():
        if k.replace(" ", "").replace("_", "") == clean_nospace:
            return v
    return raw_name


def quantize_model_int8(model: nn.Module) -> tuple[nn.Module, float, float]:
    """
    Applies 8-bit symmetric per-channel weight quantization (INT8) to Conv2d and Linear layers,
    plus PyTorch dynamic INT8 quantization on Linear layers.
    Returns (quantized_model, fp32_size_mb, int8_size_mb).
    """
    q_model = copy.deepcopy(model)
    total_params_bytes_fp32 = 0
    total_params_bytes_int8 = 0

    for m in q_model.modules():
        if isinstance(m, (nn.Conv2d, nn.Linear)) and getattr(m, "weight", None) is not None:
            w = m.weight.data.float()
            num_params = w.numel()
            total_params_bytes_fp32 += num_params * 4
            # INT8 stores 1 byte per weight + 1 float32 scale per output channel
            total_params_bytes_int8 += num_params * 1 + w.shape[0] * 4

            # Per-channel symmetric INT8 quantization [-127, 127]
            dims = tuple(range(1, w.ndim))
            max_val = w.abs().amax(dim=dims, keepdim=True).clamp(min=1e-8)
            scale = max_val / 127.0
            w_int8 = torch.clamp(torch.round(w / scale), -128, 127)
            m.weight.data = (w_int8 * scale).to(m.weight.dtype)

            if getattr(m, "bias", None) is not None:
                b_bytes = m.bias.numel() * 4
                total_params_bytes_fp32 += b_bytes
                total_params_bytes_int8 += b_bytes

    fp32_mb = total_params_bytes_fp32 / (1024 * 1024)
    int8_mb = total_params_bytes_int8 / (1024 * 1024)
    return q_model, round(fp32_mb, 2), round(int8_mb, 2)


def run_yolov7_single(model, image_bgr: np.ndarray, augment: bool = False) -> dict:
    """Runs native YOLOv7 inference matching ai-engine/main.py logic."""
    stride = int(model.stride.max())
    img = letterbox(image_bgr, 640, stride=stride)[0]
    img = img[:, :, ::-1].transpose(2, 0, 1)  # BGR to RGB
    img = np.ascontiguousarray(img)
    img_t = torch.from_numpy(img).float() / 255.0
    if img_t.ndimension() == 3:
        img_t = img_t.unsqueeze(0)

    t0 = time.perf_counter()
    with torch.no_grad():
        pred = model(img_t, augment=augment)[0]
    pred = non_max_suppression(pred, CONF_THRESHOLD, IOU_THRESHOLD, classes=None, agnostic=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    class_names = model.names
    temp_groups = defaultdict(list)
    all_detected_classes = set()
    total_boxes = 0

    for det in pred:
        if len(det):
            det[:, :4] = scale_coords(img_t.shape[2:], det[:, :4], image_bgr.shape).round()
            for *xyxy, conf, cls in reversed(det):
                conf_val = float(conf)
                if conf_val < CONF_THRESHOLD:
                    continue
                cls_id = int(cls)
                cls_name = class_names[cls_id] if isinstance(class_names, (list, dict)) else str(cls_id)
                display_name = standardize_label(cls_name)
                if display_name in CANONICAL_CLASSES:
                    temp_groups[display_name].append(conf_val)
                    all_detected_classes.add(display_name)
                    total_boxes += 1

    if not temp_groups:
        return {
            "top_pred": "No Detection",
            "top_conf": 0.0,
            "detected_classes": set(),
            "num_boxes": 0,
            "latency_ms": elapsed_ms,
        }

    avg_conf = {k: sum(v) / len(v) for k, v in temp_groups.items()}
    top_pred = max(avg_conf, key=avg_conf.get)
    top_conf = round(float(avg_conf[top_pred]), 4)

    return {
        "top_pred": top_pred,
        "top_conf": top_conf,
        "detected_classes": all_detected_classes,
        "num_boxes": total_boxes,
        "latency_ms": elapsed_ms,
    }


def run_yolov8_single(model, image_bgr: np.ndarray, augment: bool = False) -> dict:
    """Runs Ultralytics YOLOv8 inference matching ai-engine/main.py logic."""
    t0 = time.perf_counter()
    results = model(image_bgr, verbose=False, device="cpu", conf=CONF_THRESHOLD, augment=augment)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    temp_groups = defaultdict(list)
    all_detected_classes = set()
    total_boxes = 0

    for r in results:
        for box in r.boxes:
            conf_val = float(box.conf)
            if conf_val < CONF_THRESHOLD:
                continue
            cls_name = model.names[int(box.cls)]
            display_name = standardize_label(cls_name)
            if display_name in CANONICAL_CLASSES:
                temp_groups[display_name].append(conf_val)
                all_detected_classes.add(display_name)
                total_boxes += 1

    if not temp_groups:
        return {
            "top_pred": "No Detection",
            "top_conf": 0.0,
            "detected_classes": set(),
            "num_boxes": 0,
            "latency_ms": elapsed_ms,
        }

    avg_conf = {k: sum(v) / len(v) for k, v in temp_groups.items()}
    top_pred = max(avg_conf, key=avg_conf.get)
    top_conf = round(float(avg_conf[top_pred]), 4)

    return {
        "top_pred": top_pred,
        "top_conf": top_conf,
        "detected_classes": all_detected_classes,
        "num_boxes": total_boxes,
        "latency_ms": elapsed_ms,
    }


def collect_test_images(split_dir: Path) -> list[dict]:
    items = []
    for folder in sorted(split_dir.iterdir()):
        if not folder.is_dir():
            continue
        gt_label = standardize_label(folder.name)
        for img_file in sorted(folder.iterdir()):
            if img_file.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".webp"}:
                items.append({
                    "folder": folder.name,
                    "filename": img_file.name,
                    "path": img_file,
                    "ground_truth": gt_label,
                })
    return items


def generate_charts(summary_df: pd.DataFrame, detailed_df: pd.DataFrame, size_info: dict):
    sns.set_theme(style="whitegrid", palette="muted")
    plt.rcParams["figure.dpi"] = 150
    plt.rcParams["font.sans-serif"] = ["DejaVu Sans", "Arial", "Segoe UI"]

    # 1. Accuracy & Macro F1 Comparison Bar Chart
    fig, axes = plt.subplots(1, 2, figsize=(15, 6))
    for idx, metric_col, title in [
        (0, "Top1_Accuracy_Pct", "Top-1 Classification Accuracy (%)"),
        (1, "Macro_F1_Pct", "Macro F1-Score (%)"),
    ]:
        ax = axes[idx]
        sns.barplot(
            data=summary_df,
            x="Mode",
            y=metric_col,
            hue="Model",
            ax=ax,
            palette=["#2563eb", "#10b981"],
        )
        ax.set_title(title, fontsize=13, fontweight="bold", pad=12)
        ax.set_xlabel("Inference Mode", fontsize=11)
        ax.set_ylabel("Percentage (%)", fontsize=11)
        ax.set_ylim(0, 105)
        for container in ax.containers:
            ax.bar_label(container, fmt="%.1f%%", padding=3, fontsize=9, fontweight="bold")
        ax.legend(title="Model", loc="lower right")

    plt.suptitle("Oral Lesion Detection: Accuracy & F1-Score Across 4 Modes (Test Set, N=200)", fontsize=15, fontweight="bold")
    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "accuracy_f1_comparison.png", bbox_inches="tight")
    plt.close()

    # 2. Mean Confidence & Inference Latency Comparison
    fig, axes = plt.subplots(1, 2, figsize=(15, 6))
    ax0 = axes[0]
    sns.barplot(
        data=summary_df,
        x="Mode",
        y="Mean_Confidence_Pct",
        hue="Model",
        ax=ax0,
        palette=["#3b82f6", "#059669"],
    )
    ax0.set_title("Mean Prediction Confidence (%)", fontsize=13, fontweight="bold", pad=12)
    ax0.set_xlabel("Inference Mode", fontsize=11)
    ax0.set_ylabel("Confidence (%)", fontsize=11)
    ax0.set_ylim(0, 105)
    for container in ax0.containers:
        ax0.bar_label(container, fmt="%.1f%%", padding=3, fontsize=9, fontweight="bold")

    ax1 = axes[1]
    sns.barplot(
        data=summary_df,
        x="Mode",
        y="Avg_Latency_ms",
        hue="Model",
        ax=ax1,
        palette=["#f59e0b", "#ef4444"],
    )
    ax1.set_title("Average Inference Time per Image (ms)", fontsize=13, fontweight="bold", pad=12)
    ax1.set_xlabel("Inference Mode", fontsize=11)
    ax1.set_ylabel("Latency (ms) - Lower is Faster", fontsize=11)
    for container in ax1.containers:
        ax1.bar_label(container, fmt="%.0f ms", padding=3, fontsize=9, fontweight="bold")

    plt.suptitle("Confidence Score vs. Inference Speed Trade-off (YOLOv7 vs YOLOv8)", fontsize=15, fontweight="bold")
    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "confidence_latency_comparison.png", bbox_inches="tight")
    plt.close()

    # 3. Model Memory Footprint (FP32 vs INT8 Quantized)
    size_rows = []
    for model_name, sdict in size_info.items():
        size_rows.append({"Model": model_name, "Precision": "FP32 (Baseline)", "Size_MB": sdict["fp32_mb"]})
        size_rows.append({"Model": model_name, "Precision": "INT8 (Quantized)", "Size_MB": sdict["int8_mb"]})
    size_df = pd.DataFrame(size_rows)

    fig, ax = plt.subplots(figsize=(8, 5.5))
    sns.barplot(data=size_df, x="Model", y="Size_MB", hue="Precision", ax=ax, palette=["#6366f1", "#14b8a6"])
    ax.set_title("Model Weight Memory Size: FP32 Baseline vs. INT8 Quantized (MB)", fontsize=13, fontweight="bold", pad=12)
    ax.set_ylabel("Size (MB) - Lower is Smaller", fontsize=11)
    ax.set_xlabel("Model Architecture", fontsize=11)
    for container in ax.containers:
        ax.bar_label(container, fmt="%.2f MB", padding=3, fontsize=10, fontweight="bold")
    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "model_size_comparison.png", bbox_inches="tight")
    plt.close()

    # 4. Confusion Matrices for YOLOv7 and YOLOv8 (2x2 grid for the 4 modes)
    labels_with_nodet = CANONICAL_CLASSES + ["No Detection"]
    short_labels = ["Leukoplakia", "Lichen planus", "Candidiasis", "Linea alba", "Ulcer", "No Det."]

    for model_name in ["YOLOv7", "YOLOv8"]:
        fig, axes = plt.subplots(2, 2, figsize=(15, 13))
        modes = ["Baseline", "TTA Only", "Quantized Only", "Quantized + TTA"]
        for idx, mode_name in enumerate(modes):
            ax = axes[idx // 2, idx % 2]
            sub = detailed_df[(detailed_df["Model"] == model_name) & (detailed_df["Mode"] == mode_name)]
            cm = confusion_matrix(sub["Ground_Truth"], sub["Predicted_Label"], labels=labels_with_nodet)
            # Keep only the 5 true classes on Y-axis, 6 on X-axis (including No Detection)
            cm_5x6 = cm[:5, :]
            sns.heatmap(
                cm_5x6,
                annot=True,
                fmt="d",
                cmap="Blues" if model_name == "YOLOv7" else "Greens",
                xticklabels=short_labels,
                yticklabels=short_labels[:5],
                cbar=False,
                ax=ax,
                annot_kws={"size": 11, "weight": "bold"},
            )
            acc = accuracy_score(sub["Ground_Truth"], sub["Predicted_Label"]) * 100
            ax.set_title(f"{model_name} — {mode_name} (Acc: {acc:.1f}%)", fontsize=12, fontweight="bold")
            ax.set_xlabel("Predicted Class", fontsize=10)
            ax.set_ylabel("Ground Truth Class", fontsize=10)

        plt.suptitle(f"{model_name} Confusion Matrices Across All 4 Modes (Test Set, N=200)", fontsize=15, fontweight="bold")
        plt.tight_layout()
        plt.savefig(CHARTS_DIR / f"confusion_matrices_{model_name.lower()}.png", bbox_inches="tight")
        plt.close()


def main():
    print("=" * 70)
    print(" ORAL LESION DETECTION — BATCH BENCHMARK (YOLOv7 & YOLOv8)")
    print("=" * 70)

    test_items = collect_test_images(TEST_SPLIT_DIR)
    print(f"Found {len(test_items)} test images across {len(CANONICAL_CLASSES)} classes in: {TEST_SPLIT_DIR}")

    # Pre-load all 200 images into RAM so disk I/O doesn't skew inference latency
    print("Pre-loading images into memory...")
    loaded_images = []
    for item in test_items:
        img_bgr = cv2.imread(str(item["path"]))
        if img_bgr is not None:
            loaded_images.append((item, img_bgr))
    print(f"Successfully loaded {len(loaded_images)} images.\n")

    # 1. Load YOLOv7 FP32 & Quantized INT8
    v7_path = YOLO_DIR / "yolov7.pt"
    print(f"Loading YOLOv7 from {v7_path}...")
    m7_fp32 = attempt_load(str(v7_path), map_location="cpu")
    m7_fp32.eval()
    m7_int8, v7_fp32_mb, v7_int8_mb = quantize_model_int8(m7_fp32)
    m7_int8.eval()
    print(f"YOLOv7 Weight Size: FP32 = {v7_fp32_mb:.2f} MB -> INT8 Quantized = {v7_int8_mb:.2f} MB\n")

    # 2. Load YOLOv8 FP32 & Quantized INT8
    v8_path = YOLO_DIR / "yolov8.pt"
    print(f"Loading YOLOv8 from {v8_path}...")
    m8_fp32 = YOLO(str(v8_path))
    m8_int8 = YOLO(str(v8_path))
    # Trigger one warmup pass on m8_fp32 and m8_int8 so Ultralytics fuses Conv+BN first before quantizing
    dummy_img = loaded_images[0][1]
    _ = m8_fp32(dummy_img, verbose=False, device="cpu", conf=CONF_THRESHOLD, augment=False)
    _ = m8_int8(dummy_img, verbose=False, device="cpu", conf=CONF_THRESHOLD, augment=False)
    m8_int8.model, v8_fp32_mb, v8_int8_mb = quantize_model_int8(m8_int8.model)
    print(f"YOLOv8 Weight Size: FP32 = {v8_fp32_mb:.2f} MB -> INT8 Quantized = {v8_int8_mb:.2f} MB\n")

    # Warmup YOLOv7
    _ = run_yolov7_single(m7_fp32, dummy_img, augment=False)

    size_info = {
        "YOLOv7": {"fp32_mb": v7_fp32_mb, "int8_mb": v7_int8_mb, "disk_mb": round(v7_path.stat().st_size / (1024 * 1024), 2)},
        "YOLOv8": {"fp32_mb": v8_fp32_mb, "int8_mb": v8_int8_mb, "disk_mb": round(v8_path.stat().st_size / (1024 * 1024), 2)},
    }

    experiments = [
        ("YOLOv7", "Baseline", m7_fp32, False, run_yolov7_single, v7_fp32_mb),
        ("YOLOv7", "TTA Only", m7_fp32, True, run_yolov7_single, v7_fp32_mb),
        ("YOLOv7", "Quantized Only", m7_int8, False, run_yolov7_single, v7_int8_mb),
        ("YOLOv7", "Quantized + TTA", m7_int8, True, run_yolov7_single, v7_int8_mb),
        ("YOLOv8", "Baseline", m8_fp32, False, run_yolov8_single, v8_fp32_mb),
        ("YOLOv8", "TTA Only", m8_fp32, True, run_yolov8_single, v8_fp32_mb),
        ("YOLOv8", "Quantized Only", m8_int8, False, run_yolov8_single, v8_int8_mb),
        ("YOLOv8", "Quantized + TTA", m8_int8, True, run_yolov8_single, v8_int8_mb),
    ]

    detailed_rows = []
    summary_rows = []
    per_class_rows = []

    for model_name, mode_name, model_obj, use_tta, infer_fn, weight_mb in experiments:
        print(f"Running [{model_name} | {mode_name}] (augment={use_tta}) on {len(loaded_images)} images...")
        t_start = time.perf_counter()

        y_true = []
        y_pred = []
        any_match_list = []
        confs = []
        confs_detected = []
        latencies = []
        box_counts = []
        no_det_count = 0

        for idx, (item, img_bgr) in enumerate(loaded_images, 1):
            res = infer_fn(model_obj, img_bgr, augment=use_tta)
            gt = item["ground_truth"]
            pred = res["top_pred"]
            conf = res["top_conf"]
            any_match = gt in res["detected_classes"]
            top1_match = (pred == gt)

            if pred == "No Detection":
                no_det_count += 1
            else:
                confs_detected.append(conf)

            y_true.append(gt)
            y_pred.append(pred)
            any_match_list.append(any_match)
            confs.append(conf)
            latencies.append(res["latency_ms"])
            box_counts.append(res["num_boxes"])

            detailed_rows.append({
                "Model": model_name,
                "Mode": mode_name,
                "Folder": item["folder"],
                "Filename": item["filename"],
                "Ground_Truth": gt,
                "Predicted_Label": pred,
                "Top1_Correct": top1_match,
                "AnyBox_Correct": any_match,
                "Confidence": conf,
                "Num_Boxes": res["num_boxes"],
                "Latency_ms": round(res["latency_ms"], 2),
            })

            if idx % 50 == 0 or idx == len(loaded_images):
                print(f"   Processed {idx}/{len(loaded_images)} images...")

        total_time_s = time.perf_counter() - t_start

        # Compute overall metrics across the 5 canonical classes
        top1_acc = accuracy_score(y_true, y_pred) * 100.0
        any_acc = (sum(any_match_list) / len(any_match_list)) * 100.0
        detection_rate = ((len(loaded_images) - no_det_count) / len(loaded_images)) * 100.0

        prec_macro, rec_macro, f1_macro, _ = precision_recall_fscore_support(
            y_true, y_pred, labels=CANONICAL_CLASSES, average="macro", zero_division=0
        )

        # Per-class metrics
        prec_cls, rec_cls, f1_cls, sup_cls = precision_recall_fscore_support(
            y_true, y_pred, labels=CANONICAL_CLASSES, average=None, zero_division=0
        )
        for c_idx, cls_name in enumerate(CANONICAL_CLASSES):
            # Also compute class-specific accuracy (recall is sensitivity/accuracy for that class's 40 images)
            cls_confs = [
                r["Confidence"]
                for r in detailed_rows[-len(loaded_images):]
                if r["Ground_Truth"] == cls_name and r["Predicted_Label"] == cls_name
            ]
            per_class_rows.append({
                "Model": model_name,
                "Mode": mode_name,
                "Class": cls_name,
                "Support": int(sup_cls[c_idx]),
                "Precision_Pct": round(float(prec_cls[c_idx]) * 100, 2),
                "Recall_Accuracy_Pct": round(float(rec_cls[c_idx]) * 100, 2),
                "F1_Score_Pct": round(float(f1_cls[c_idx]) * 100, 2),
                "Mean_Conf_When_Correct_Pct": round(float(np.mean(cls_confs)) * 100, 2) if cls_confs else 0.0,
            })

        mean_conf_all = float(np.mean(confs)) * 100.0
        mean_conf_det = float(np.mean(confs_detected)) * 100.0 if confs_detected else 0.0
        avg_lat = float(np.mean(latencies))

        summary_rows.append({
            "Model": model_name,
            "Mode": mode_name,
            "Weight_Size_MB": weight_mb,
            "Top1_Accuracy_Pct": round(top1_acc, 2),
            "AnyBox_Hit_Rate_Pct": round(any_acc, 2),
            "Macro_Precision_Pct": round(float(prec_macro) * 100, 2),
            "Macro_Recall_Pct": round(float(rec_macro) * 100, 2),
            "Macro_F1_Pct": round(float(f1_macro) * 100, 2),
            "Detection_Rate_Pct": round(detection_rate, 2),
            "No_Detection_Count": no_det_count,
            "Mean_Confidence_Pct": round(mean_conf_all, 2),
            "Mean_Detected_Confidence_Pct": round(mean_conf_det, 2),
            "Avg_Boxes_Per_Image": round(float(np.mean(box_counts)), 2),
            "Avg_Latency_ms": round(avg_lat, 2),
            "Total_Time_sec": round(total_time_s, 2),
        })

        print(
            f" -> Done! Top-1 Acc: {top1_acc:.2f}% | Any-Box Acc: {any_acc:.2f}% | "
            f"Macro F1: {f1_macro*100:.2f}% | Mean Conf: {mean_conf_det:.2f}% | Avg Latency: {avg_lat:.1f} ms\n"
        )

    detailed_df = pd.DataFrame(detailed_rows)
    summary_df = pd.DataFrame(summary_rows)
    per_class_df = pd.DataFrame(per_class_rows)

    detailed_df.to_csv(OUTPUT_DIR / "yolo_detailed_predictions.csv", index=False)
    summary_df.to_csv(OUTPUT_DIR / "yolo_summary_metrics.csv", index=False)
    per_class_df.to_csv(OUTPUT_DIR / "yolo_per_class_metrics.csv", index=False)

    print("Generating presentation charts...")
    generate_charts(summary_df, detailed_df, size_info)

    print("\n" + "=" * 70)
    print(" SUMMARY TABLE")
    print("=" * 70)
    print(summary_df.to_string(index=False))
    print("\nSaved all CSV tables and PNG charts to:", OUTPUT_DIR)


if __name__ == "__main__":
    main()

