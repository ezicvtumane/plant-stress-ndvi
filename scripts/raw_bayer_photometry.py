"""Calculate comparative Bayer-channel photometry for the two tube DNGs.

First decode both DNG files with scripts/decode_dng_raw.py. Then run:
  python scripts/raw_bayer_photometry.py --mosaic-dir source_dng \
      --output data/spectral_validation/raw_bayer_photometry_2026-11-27_2026-12-12.csv

ROI coordinates are in the DNG oriented display coordinate system, and the
script maps them back to the original CFA mosaic. Labels describe visible tube
colour only; do not infer Healthy/Chlorosis identities without lab records.
"""
from pathlib import Path
import argparse
import csv
import numpy as np

BLACK = 16368 / 256
WHITE = 1023
CONFIGS = {
    "IMG20261127154210": {
        "date": "2026-11-27 15:42:10", "container": "microcentrifuge_tube",
        "samples": [
            ("clear_tube", (790, 1120, 940, 1880)),
            ("pale_green_tube", (1470, 1120, 1620, 1880)),
            ("deep_green_tube", (2240, 1120, 2390, 1880)),
        ],
    },
    "IMG20261212183326": {
        "date": "2026-12-12 18:33:26", "container": "glass_test_tube",
        "samples": [
            ("green_tube", (1310, 1500, 1450, 3000)),
            ("pale_tube", (1730, 1500, 1870, 3000)),
            ("clear_tube", (2280, 1500, 2420, 3000)),
        ],
    },
}

def channel_roi(raw: np.ndarray, box):
    x1, y1, x2, y2 = box
    h, _ = raw.shape
    # DNG Orientation=6: preview coordinates are raw rotated 90 degrees CW.
    raw_y1, raw_y2 = h - x2, h - x1
    raw_x1, raw_x2 = y1, y2
    patch = raw[raw_y1:raw_y2, raw_x1:raw_x2]
    if patch.shape[0] % 2 or patch.shape[1] % 2:
        raise ValueError(f"ROI must have even dimensions: {box} -> {patch.shape}")
    # CFA repeat pattern is BGGR: B G1 / G2 R.
    return {
        "B": patch[0::2, 0::2].astype(np.float64) - BLACK,
        "G1": patch[0::2, 1::2].astype(np.float64) - BLACK,
        "G2": patch[1::2, 0::2].astype(np.float64) - BLACK,
        "R": patch[1::2, 1::2].astype(np.float64) - BLACK,
    }

def calculate(mosaic_dir: Path):
    rows = []
    for stem, cfg in CONFIGS.items():
        raw = np.load(mosaic_dir / f"{stem}_raw_mosaic.npy")
        frame_rows = []
        for label, box in cfg["samples"]:
            ch = channel_roi(raw, box)
            r = float(ch["R"].mean())
            g1 = float(ch["G1"].mean())
            g2 = float(ch["G2"].mean())
            g = (g1 + g2) / 2
            b = float(ch["B"].mean())
            row = {
                "source_dng": f"{stem}.dng", "capture_time": cfg["date"],
                "container_type": cfg["container"], "visual_label_only": label,
                "roi_x1": box[0], "roi_y1": box[1], "roi_x2": box[2], "roi_y2": box[3],
                "cfa_pattern": "BGGR", "black_level_DN": BLACK, "white_level_DN": WHITE,
                "raw_decode": "lossless-JPEG CFA tile data from DNG SubIFD",
                "processing": "black-level subtraction; no demosaic, white balance, or tone curve",
                "raw_pixels_per_channel": int(ch["R"].size),
                "R_mean_DN": r, "G1_mean_DN": g1, "G2_mean_DN": g2,
                "G_mean_DN": g, "B_mean_DN": b,
                "R_median_DN": float(np.median(ch["R"])),
                "G_median_DN": float((np.median(ch["G1"]) + np.median(ch["G2"])) / 2),
                "B_median_DN": float(np.median(ch["B"])),
                "R_p10_DN": float(np.percentile(ch["R"], 10)),
                "R_p90_DN": float(np.percentile(ch["R"], 90)),
                "G_p10_DN": float((np.percentile(ch["G1"], 10) + np.percentile(ch["G2"], 10)) / 2),
                "G_p90_DN": float((np.percentile(ch["G1"], 90) + np.percentile(ch["G2"], 90)) / 2),
                "B_p10_DN": float(np.percentile(ch["B"], 10)),
                "B_p90_DN": float(np.percentile(ch["B"], 90)),
                "R_over_G": r / g, "B_over_G": b / g,
            }
            rows.append(row)
            frame_rows.append(row)
        clear = next(x for x in frame_rows if x["visual_label_only"] == "clear_tube")
        for row in frame_rows:
            relative = row["R_over_G"] / clear["R_over_G"]
            row["R_G_ratio_relative_to_clear"] = relative
            row["R_G_ratio_lower_vs_clear_pct"] = (1 - relative) * 100
    return rows

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mosaic-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = calculate(args.mosaic_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print("saved", args.output)
    for row in rows:
        print(row["capture_time"], row["visual_label_only"],
              f"R/G={row['R_over_G']:.4f}",
              f"relative={row['R_G_ratio_relative_to_clear']*100:.1f}%",
              f"lower={row['R_G_ratio_lower_vs_clear_pct']:.1f}%")

if __name__ == "__main__":
    main()
