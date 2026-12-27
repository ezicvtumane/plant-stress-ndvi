# -*- coding: utf-8 -*-
"""
График температурного перепада лист–воздух (ΔT) и дефицита давления пара (VPD)
по реальным измерениям опыта Wave 2.

По умолчанию читается data/experiments/exp_1792918800/measurements_wave2.csv.
Синтетический демонстрационный ряд строится только при явном --mock-demo.
Совместное отображение ΔT и VPD помогает сравнить динамику, но не доказывает
единственную причину изменения температуры листьев.
"""

import argparse
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def generate_mock_timeseries() -> dict:
    """Синтетический демонстрационный ряд. Не является результатом эксперимента."""
    days = [
        "День 0\n(база)",
        "День 1",
        "День 2",
        "День 3\n(превенция)",
        "День 4\n(реакция)",
        "День 5",
        "День 6",
    ]
    return {
        "time_labels": days,
        "x_indices": np.arange(len(days)),
        "control": {"mean": np.array([-1.60, -1.55, -1.50, -1.47, -1.55, -2.00, -1.87]), "se": np.repeat(0.08, 7)},
        "prevention": {"mean": np.array([-1.60, -1.52, -1.20, -0.87, -1.20, -1.85, -1.75]), "se": np.repeat(0.08, 7)},
        "reaction": {"mean": np.array([-1.60, -1.50, -1.15, -0.95, 0.20, -1.13, -1.05]), "se": np.repeat(0.10, 7)},
        "vpd": {"mean": np.array([1.50, 1.55, 1.60, 1.70, 1.80, 1.85, 1.93]), "se": np.repeat(0.04, 7)},
        "is_demo": True,
    }


def build_data_from_csv(csv_path: str) -> dict:
    """Сводит журнал к средним ΔT и VPD по датам и группам K/P/R."""
    df = pd.read_csv(csv_path)
    required = {"ID", "Timestamp", "Delta_T_C", "VPD_kPa"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"В CSV отсутствуют обязательные столбцы: {', '.join(sorted(missing))}")

    df = df.copy()
    df["ID"] = df["ID"].astype(str).str.strip()
    df["cohort_code"] = df["ID"].str[:1].str.upper()
    df = df[df["cohort_code"].isin(["K", "P", "R"])].copy()
    df["Delta_T_C"] = pd.to_numeric(df["Delta_T_C"], errors="coerce")
    df["VPD_kPa"] = pd.to_numeric(df["VPD_kPa"], errors="coerce")
    df["date"] = pd.to_datetime(df["Timestamp"].astype(str).str[:10], errors="coerce")
    df = df.dropna(subset=["date", "Delta_T_C", "VPD_kPa"])

    if df.empty:
        raise ValueError("В CSV нет пригодных измерений групп K/P/R.")
    dates = sorted(df["date"].dt.strftime("%Y-%m-%d").unique())
    if len(dates) < 2:
        raise ValueError("Для графика нужно не менее двух дат с измерениями.")

    day_strings = df["date"].dt.strftime("%Y-%m-%d")
    labels = []
    for i, day in enumerate(dates):
        date_label = pd.Timestamp(day).strftime("%d.%m")
        labels.append(f"День {i}\n({date_label})")

    result = {
        "time_labels": labels,
        "x_indices": np.arange(len(dates)),
        "is_demo": False,
    }
    mapping = {"K": "control", "P": "prevention", "R": "reaction"}

    for code, key in mapping.items():
        means, ses = [], []
        for day in dates:
            values = df.loc[(day_strings == day) & (df["cohort_code"] == code), "Delta_T_C"].dropna()
            if len(values) < 2:
                raise ValueError(f"Для группы {code} на {day} найдено менее двух значений ΔT.")
            means.append(float(values.mean()))
            ses.append(float(values.std(ddof=1) / np.sqrt(len(values))))
        result[key] = {"mean": np.asarray(means), "se": np.asarray(ses)}

    vpd_means, vpd_ses = [], []
    for day in dates:
        values = df.loc[day_strings == day, "VPD_kPa"].dropna()
        if len(values) < 2:
            raise ValueError(f"На {day} найдено менее двух измерений VPD.")
        vpd_means.append(float(values.mean()))
        vpd_ses.append(float(values.std(ddof=1) / np.sqrt(len(values))))
    result["vpd"] = {"mean": np.asarray(vpd_means), "se": np.asarray(vpd_ses)}
    return result


def render_combined_chart(data: dict, theme: str = "dark", out_path: str = "delta_t_vs_vpd.png") -> None:
    """Строит двухосевой график средних значений ± стандартная ошибка."""
    dark = theme == "dark"
    bg = "#0B1120" if dark else "#FFFFFF"
    card = "#111C35" if dark else "#F8FAFC"
    text = "#F8FAFC" if dark else "#0F172A"
    muted = "#94A3B8" if dark else "#475569"
    grid = "#1E293B" if dark else "#E2E8F0"
    zero = "#475569" if dark else "#94A3B8"
    green = "#10B981" if dark else "#059669"
    amber = "#F59E0B" if dark else "#D97706"
    blue = "#3B82F6" if dark else "#1D4ED8"
    cyan = "#06B6D4" if dark else "#0891B2"

    fig = plt.figure(figsize=(16, 9), dpi=120)
    fig.patch.set_facecolor(bg)
    ax = fig.add_axes([0.09, 0.16, 0.80, 0.66])
    ax.set_facecolor(bg)

    x = data["x_indices"]
    labels = data["time_labels"]
    k, p, r, vpd = data["control"], data["prevention"], data["reaction"], data["vpd"]

    ax.grid(True, color=grid, linestyle="--", linewidth=1.0, alpha=0.75, zorder=0)
    ax.axhline(0.0, color=zero, linewidth=1.4, zorder=1)
    ax.set_ylabel("ΔT = T листа − T воздуха (°C)", fontsize=14, color=text, fontweight="bold")
    ax.tick_params(axis="y", colors=text, labelsize=12)
    ax.tick_params(axis="x", colors=text, labelsize=11)
    ax.set_xlim(-0.35, len(x) - 0.65)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=11, fontweight="bold")

    all_values = np.concatenate([k["mean"], p["mean"], r["mean"]])
    ymin = min(-2.2, float(all_values.min()) - 0.35)
    ymax = max(0.8, float(all_values.max()) + 0.45)
    ax.set_ylim(ymin, ymax)

    for series, colour, marker, label in [
        (k, green, "o", "Контроль (K1–K6)"),
        (p, amber, "D", "Превенция (P1–P6)"),
        (r, blue, "s", "Реакция (R1–R6)"),
    ]:
        ax.fill_between(x, series["mean"] - series["se"], series["mean"] + series["se"],
                        color=colour, alpha=0.15, zorder=2)
        ax.plot(x, series["mean"], color=colour, linewidth=3, marker=marker, markersize=8,
                markerfacecolor=colour, markeredgecolor="#FFFFFF", markeredgewidth=1.5,
                label=label, zorder=5)

    ax2 = ax.twinx()
    ax2.set_facecolor("none")
    vpd_low = vpd["mean"] - vpd["se"]
    vpd_high = vpd["mean"] + vpd["se"]
    ax2.fill_between(x, vpd_low, vpd_high, color=cyan, alpha=0.14, zorder=1)
    ax2.plot(x, vpd["mean"], color=cyan, linestyle="--", linewidth=2.5, marker="^",
             markersize=7, label="VPD (SHT30)", zorder=4)
    ax2.set_ylabel("VPD (кПа)", fontsize=14, color=cyan, fontweight="bold")
    ax2.tick_params(axis="y", colors=cyan, labelsize=12)
    vmin = max(0.0, float(vpd_low.min()) - 0.25)
    vmax = float(vpd_high.max()) + 0.25
    ax2.set_ylim(vmin, vmax)

    # In the Wave 2 journal, the prevention trigger was reached on Day 3 (12 Nov),
    # and the reaction group reached the visible-turgor trigger on Day 4 (13 Nov).
    if len(x) > 3:
        delta_delta = float(p["mean"][3] - k["mean"][3])
        ax.annotate(
            f"Превенция, 12.11\nΔΔT = {delta_delta:+.2f} °C\nПолив выполнил оператор",
            xy=(x[3], p["mean"][3]), xytext=(x[3] - 1.5, ymax - 0.7),
            arrowprops=dict(arrowstyle="->", color=amber, lw=1.8),
            bbox=dict(boxstyle="round,pad=0.4", facecolor=card, edgecolor=amber, alpha=0.95),
            color=text, fontsize=9.5, fontweight="bold", zorder=10,
        )
    if len(x) > 4:
        ax.annotate(
            "Реакция, 13.11\nПорог по тургору достигнут\nПолив выполнил оператор",
            xy=(x[4], r["mean"][4]), xytext=(x[4] + 0.2, ymin + 0.25),
            arrowprops=dict(arrowstyle="->", color=blue, lw=1.8),
            bbox=dict(boxstyle="round,pad=0.4", facecolor=card, edgecolor=blue, alpha=0.95),
            color=text, fontsize=9.5, fontweight="bold", zorder=10,
        )

    note = ("Демонстрационные синтетические данные — не результат опыта"
            if data.get("is_demo") else
            "VPD показан для сопоставления с ΔT; график не устанавливает единственную причину изменения температуры.")
    ax.text(0.5, 1.12, note, transform=ax.transAxes, ha="center", va="center",
            color=muted, fontsize=10, wrap=True)

    ax.set_title("Температурный отклик листьев и микроклимат Wave 2",
                 fontsize=17, color=text, fontweight="bold", pad=18)
    lines1, labels1 = ax.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax.legend(lines1 + lines2, labels1 + labels2, loc="upper left",
              facecolor=card, edgecolor=grid, fontsize=10, labelcolor=text, framealpha=0.95)

    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    fig.savefig(out_path, facecolor=fig.get_facecolor(), edgecolor="none", bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    default_csv = PROJECT_ROOT / "data" / "experiments" / "exp_1792918800" / "measurements_wave2.csv"
    parser = argparse.ArgumentParser(description="График ΔT и VPD по измерениям Wave 2")
    parser.add_argument("--csv", type=str, default=str(default_csv), help="Путь к реальному measurements_wave2.csv")
    parser.add_argument("--mock-demo", action="store_true", help="Явно построить демонстрационный график на синтетических данных")
    parser.add_argument("--theme", type=str, default="both", choices=["dark", "light", "both"], help="Цветовая тема")
    args = parser.parse_args()

    if args.mock_demo:
        data = generate_mock_timeseries()
        print("[i] Используются демонстрационные данные; это не результат эксперимента.")
    else:
        if not os.path.isfile(args.csv):
            parser.error(f"Файл измерений не найден: {args.csv}. Для демонстрации используйте --mock-demo.")
        try:
            data = build_data_from_csv(args.csv)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"[*] Загружены реальные измерения из {args.csv}")

    docs_dir = PROJECT_ROOT / "docs" / "images"
    static_dir = PROJECT_ROOT / "static" / "charts"
    docs_dir.mkdir(parents=True, exist_ok=True)
    static_dir.mkdir(parents=True, exist_ok=True)
    import shutil

    themes = ["dark", "light"] if args.theme == "both" else [args.theme]
    for theme in themes:
        filename = f"wave2_delta_t_vs_vpd_{theme}.png"
        docs_path = docs_dir / filename
        static_path = static_dir / filename
        render_combined_chart(data, theme=theme, out_path=str(docs_path))
        shutil.copyfile(docs_path, static_path)
        print(f"[+] Сохранён график: {docs_path}")


if __name__ == "__main__":
    main()
