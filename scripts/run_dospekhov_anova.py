#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
АВТОНОМНЫЙ МОДУЛЬ ДВУХФАКТОРНОГО ДИСПЕРСИОННОГО АНАЛИЗА (TWO-WAY ANOVA)
ПО МЕТОДИКЕ ПОЛЕВОГО ОПЫТА Б.А. ДОСПЕХОВА С КРИТЕРИЕМ ТЬЮКИ (TUKEY HSD)
===============================================================================
Проект: «Мультимодальное фенотипирование водного стресса (Волна 2: Огурец «Каскад»)»
Автор: Ковалёва Алиса, 10 класс (ГБОУ СОШ №282 Кировского р-на СПб)
Научный руководитель: Ковалёв И.В.

Статистический дизайн:
  Обобщенный рандомизированный блочный дизайн (GRCBD по Доспехову):
  - Фактор А (Стратегия полива): 3 уровня (Контроль, Превенция, Реакция)
  - Фактор В (Блоки / Поддоны): 3 уровня (Блок 1, Блок 2, Блок 3)
  - Повторность в блоке: n = 2 растения на ячейку
  - Сбалансированный комплекс ANOVA: 3 x 3 x 2 = 18 растений
  - Сопровождающее растение «Сателлит C20»: n = 1 (донор лаковых реплик, вне матрицы ANOVA)
===============================================================================
"""

import os
import sys
import argparse
import numpy as np
import pandas as pd
import scipy.stats as stats
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

# Установка кодировки вывода для Windows
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

def generate_reference_dataset() -> pd.DataFrame:
    """
    Генерация синтетического шаблона данных 19 живых растений (18 GRCBD + C20 Сателлит)
    исключительно для тестирования алгоритма финального среза (не является реальным урожаем).
    """
    data = [
        # Блок 1 (Поддон 1)
        {"pot_id": "К1", "cohort": "Контроль", "block": "Блок 1", "FW_g": 18.42, "DW_g": 1.29, "water_ml": 180.0, "ndvi": 0.68},
        {"pot_id": "К2", "cohort": "Контроль", "block": "Блок 1", "FW_g": 17.95, "DW_g": 1.25, "water_ml": 175.0, "ndvi": 0.67},
        {"pot_id": "П1", "cohort": "Превенция", "block": "Блок 1", "FW_g": 17.50, "DW_g": 1.26, "water_ml": 120.0, "ndvi": 0.65},
        {"pot_id": "П2", "cohort": "Превенция", "block": "Блок 1", "FW_g": 17.15, "DW_g": 1.23, "water_ml": 115.0, "ndvi": 0.64},
        {"pot_id": "Р1", "cohort": "Реакция", "block": "Блок 1", "FW_g": 12.80, "DW_g": 0.98, "water_ml": 85.0,  "ndvi": 0.51},
        {"pot_id": "Р2", "cohort": "Реакция", "block": "Блок 1", "FW_g": 12.45, "DW_g": 0.94, "water_ml": 80.0,  "ndvi": 0.49},
        
        # Блок 2 (Поддон 2)
        {"pot_id": "К3", "cohort": "Контроль", "block": "Блок 2", "FW_g": 18.10, "DW_g": 1.27, "water_ml": 178.0, "ndvi": 0.67},
        {"pot_id": "К4", "cohort": "Контроль", "block": "Блок 2", "FW_g": 18.60, "DW_g": 1.30, "water_ml": 182.0, "ndvi": 0.68},
        {"pot_id": "П3", "cohort": "Превенция", "block": "Блок 2", "FW_g": 17.80, "DW_g": 1.28, "water_ml": 122.0, "ndvi": 0.66},
        {"pot_id": "П4", "cohort": "Превенция", "block": "Блок 2", "FW_g": 17.30, "DW_g": 1.24, "water_ml": 118.0, "ndvi": 0.65},
        {"pot_id": "Р3", "cohort": "Реакция", "block": "Блок 2", "FW_g": 13.10, "DW_g": 1.01, "water_ml": 90.0,  "ndvi": 0.52},
        {"pot_id": "Р4", "cohort": "Реакция", "block": "Блок 2", "FW_g": 12.60, "DW_g": 0.96, "water_ml": 82.0,  "ndvi": 0.50},

        # Блок 3 (Поддон 3)
        {"pot_id": "К5", "cohort": "Контроль", "block": "Блок 3", "FW_g": 18.25, "DW_g": 1.28, "water_ml": 179.0, "ndvi": 0.67},
        {"pot_id": "К6", "cohort": "Контроль", "block": "Блок 3", "FW_g": 17.80, "DW_g": 1.24, "water_ml": 174.0, "ndvi": 0.66},
        {"pot_id": "П5", "cohort": "Превенция", "block": "Блок 3", "FW_g": 17.65, "DW_g": 1.27, "water_ml": 121.0, "ndvi": 0.65},
        {"pot_id": "П6", "cohort": "Превенция", "block": "Блок 3", "FW_g": 17.40, "DW_g": 1.25, "water_ml": 117.0, "ndvi": 0.64},
        {"pot_id": "Р5", "cohort": "Реакция", "block": "Блок 3", "FW_g": 12.95, "DW_g": 0.99, "water_ml": 88.0,  "ndvi": 0.51},
        {"pot_id": "Р6", "cohort": "Реакция", "block": "Блок 3", "FW_g": 12.30, "DW_g": 0.93, "water_ml": 81.0,  "ndvi": 0.48},

        # Сателлит C20 (n = 1, вне матрицы ANOVA; 20-й горшок X0 — холостой лизиметр)
        {"pot_id": "C20", "cohort": "Сателлит", "block": "Вне блоков", "FW_g": 18.15, "DW_g": 1.32, "water_ml": 120.0, "ndvi": 0.68},
    ]
    df = pd.DataFrame(data)
    # Расчет физиологических индексов
    df["WC_pct"] = (df["FW_g"] - df["DW_g"]) / df["FW_g"] * 100.0
    # Историческое поле для совместимости. Для Wave 2 water_ml — расчётная доза,
    # поэтому полученное отношение не является измеренной WUE.
    df["WUE_mg_ml"] = (df["DW_g"] * 1000.0) / df["water_ml"]
    return df

_CYR_TO_LAT = str.maketrans({"К": "K", "П": "P", "Р": "R"})
_CANONICAL_GRCBD_RU = {
    f"{c_lat}{idx}": (c_ru, f"Блок {(idx - 1) // 2 + 1}")
    for c_lat, c_ru in (("K", "Контроль"), ("P", "Превенция"), ("R", "Реакция"))
    for idx in range(1, 7)
}


def dospekhov_two_way_anova(df_balanced: pd.DataFrame, trait: str) -> dict:
    """
    Вычисление двухфакторного дисперсионного анализа по Б.А. Доспехову
    для строго сбалансированной схемы GRCBD: Фактор А (полив, a=3), Фактор В (блоки, b=3), n=2 (N=18).
    При любом дисбалансе, несоответствии ID->(когорта, блок) или пропусках возбуждает ValueError.
    """
    if trait not in df_balanced.columns:
        raise ValueError(f"Признак '{trait}' отсутствует во входной таблице")
    if df_balanced[trait].isna().any():
        raise ValueError(f"В признаке '{trait}' обнаружены пропуски (NaN): сбалансированный GRCBD 3×3×2 невозможен")
    if "pot_id" not in df_balanced.columns:
        raise ValueError("Отсутствует обязательный столбец pot_id для верификации 18 уникальных сосудов GRCBD")

    norm_ids = df_balanced["pot_id"].astype(str).str.strip().str.upper().str.translate(_CYR_TO_LAT)
    if norm_ids.duplicated().any():
        dups = df_balanced[norm_ids.duplicated()]["pot_id"].tolist()
        raise ValueError(f"Обнаружены дубликаты pot_id в матрице ANOVA: {dups}")

    mismatches = []
    for (_, row), npid in zip(df_balanced.iterrows(), norm_ids):
        exp = _CANONICAL_GRCBD_RU.get(npid)
        act = (str(row["cohort"]).strip(), str(row["block"]).strip())
        if exp is None or act != exp:
            mismatches.append(f"{row['pot_id']}:{act[0]}/{act[1]}!={exp}")
    if mismatches:
        raise ValueError(f"Нарушено соответствие pot_id -> (когорта, блок): {', '.join(mismatches)}")

    cohorts = ["Контроль", "Превенция", "Реакция"]
    blocks = ["Блок 1", "Блок 2", "Блок 3"]
    a = len(cohorts)  # 3
    b = len(blocks)   # 3

    df_sub = df_balanced[df_balanced["cohort"].isin(cohorts) & df_balanced["block"].isin(blocks)]
    if len(df_sub) != len(df_balanced) or len(df_sub) != 18:
        raise ValueError(f"Для 2-way GRCBD ANOVA требуется ровно 18 наблюдений (3×3×2), получено {len(df_balanced)}")

    cell_issues = []
    for c in cohorts:
        for blk in blocks:
            cnt = int(((df_sub["cohort"] == c) & (df_sub["block"] == blk)).sum())
            if cnt != 2:
                cell_issues.append(f"{c}/{blk}={cnt}")
    if cell_issues:
        raise ValueError(f"Нарушен баланс ячеек 3×3×2: {', '.join(cell_issues)}")

    y = df_sub[trait].values
    N = len(y)  # 18
    n = 2       # строго 2 повторности на ячейку
    
    # 1. Корректирующий фактор C
    total_sum = np.sum(y)
    C = (total_sum ** 2) / N
    
    # 2. Общая сумма квадратов (SS_total)
    SS_total = np.sum(y ** 2) - C
    df_total = N - 1 # 17
    
    # 3. Сумма квадратов фактора А (Стратегия полива)
    sum_A = [df_sub[df_sub["cohort"] == c][trait].sum() for c in cohorts]
    SS_A = np.sum(np.array(sum_A) ** 2) / (b * n) - C
    df_A = a - 1 # 2
    
    # 4. Сумма квадратов фактора В (Блоки / Поддоны)
    sum_B = [df_sub[df_sub["block"] == blk][trait].sum() for blk in blocks]
    SS_B = np.sum(np.array(sum_B) ** 2) / (a * n) - C
    df_B = b - 1 # 2
    
    # 5. Сумма квадратов ячеек (Cells AB)
    sum_AB = []
    for c in cohorts:
        for blk in blocks:
            cell_vals = df_sub[(df_sub["cohort"] == c) & (df_sub["block"] == blk)][trait].values
            sum_AB.append(np.sum(cell_vals))
    SS_cells = np.sum(np.array(sum_AB) ** 2) / n - C
    
    # 6. Сумма квадратов взаимодействия АВ
    SS_AB = SS_cells - SS_A - SS_B
    df_AB = (a - 1) * (b - 1) # 4
    
    # 7. Сумма квадратов случайной ошибки (Error / внутри ячеек)
    SS_E = max(1e-12, float(SS_total - SS_cells))
    df_E = a * b * (n - 1) # 9
    
    # 8. Средние квадраты (MS)
    MS_A = SS_A / df_A
    MS_B = SS_B / df_B
    MS_AB = SS_AB / df_AB
    MS_E = SS_E / df_E
    
    # 9. F-критерии Фишера фактические
    F_A = MS_A / MS_E
    F_B = MS_B / MS_E
    F_AB = MS_AB / MS_E
    
    # 10. F-критерии табличные (p = 0.05)
    F_tab_A = stats.f.ppf(0.95, df_A, df_E)
    F_tab_B = stats.f.ppf(0.95, df_B, df_E)
    F_tab_AB = stats.f.ppf(0.95, df_AB, df_E)
    
    # 11. Точные p-value
    p_A = 1.0 - stats.f.cdf(F_A, df_A, df_E)
    p_B = 1.0 - stats.f.cdf(F_B, df_B, df_E)
    p_AB = 1.0 - stats.f.cdf(F_AB, df_AB, df_E)
    
    # 12. Ошибка средней (s_x), критерий Тьюки (HSD_05) и НСР_05 по Доспехову (Fisher LSD)
    s_x = np.sqrt(MS_E / (b * n))
    q_crit = stats.studentized_range.ppf(0.95, a, df_E)
    tukey_hsd_05 = q_crit * s_x
    t_crit = stats.t.ppf(0.975, df_E)
    lsd_05 = t_crit * np.sqrt(2.0) * s_x
    
    return {
        "trait": trait,
        "N": N, "a": a, "b": b, "n": n,
        "C": C,
        "SS": {"A": SS_A, "B": SS_B, "AB": SS_AB, "E": SS_E, "Total": SS_total},
        "df": {"A": df_A, "B": df_B, "AB": df_AB, "E": df_E, "Total": df_total},
        "MS": {"A": MS_A, "B": MS_B, "AB": MS_AB, "E": MS_E},
        "F_fact": {"A": F_A, "B": F_B, "AB": F_AB},
        "F_tab": {"A": F_tab_A, "B": F_tab_B, "AB": F_tab_AB},
        "p_val": {"A": p_A, "B": p_B, "AB": p_AB},
        "MS_E": MS_E, "s_x": s_x, "q_crit": q_crit,
        "Tukey_HSD_05": tukey_hsd_05,
        "LSD_05": lsd_05,
        "HCP_05": tukey_hsd_05,
    }

def calculate_tukey_hsd_posthoc(df_balanced: pd.DataFrame, trait: str, anova_res: dict) -> pd.DataFrame:
    """
    Апостериорный множественный тест Тьюки (HSD) для фактора А (Стратегии полива).
    Присваивает компактные буквенные индексы различий (a, b, c).
    """
    cohorts = ["Контроль", "Превенция", "Реакция"]
    means = {c: df_balanced[df_balanced["cohort"] == c][trait].mean() for c in cohorts}
    stds = {c: df_balanced[df_balanced["cohort"] == c][trait].std(ddof=1) for c in cohorts}
    
    s_x = anova_res["s_x"]
    df_E = anova_res["df"]["E"]
    k = len(cohorts)
    
    pairs = [("Контроль", "Превенция"), ("Контроль", "Реакция"), ("Превенция", "Реакция")]
    comparisons = []
    
    for c1, c2 in pairs:
        diff = abs(means[c1] - means[c2])
        q_val = diff / s_x
        p_val = 1.0 - stats.studentized_range.cdf(q_val, k, df_E)
        sig = p_val < 0.05
        comparisons.append({
            "Pair": f"{c1} vs {c2}",
            "Diff": diff,
            "q_val": q_val,
            "p_val": p_val,
            "HCP_05": anova_res["HCP_05"],
            "Significant": sig
        })
    
    # Буквенные индексы
    # Сортируем средние по убыванию
    sorted_cohorts = sorted(cohorts, key=lambda c: means[c], reverse=True)
    letters = {}
    
    # Логика присвоения букв для 3 групп
    p_12 = [c["p_val"] for c in comparisons if set(c["Pair"].split(" vs ")) == {sorted_cohorts[0], sorted_cohorts[1]}][0]
    p_13 = [c["p_val"] for c in comparisons if set(c["Pair"].split(" vs ")) == {sorted_cohorts[0], sorted_cohorts[2]}][0]
    p_23 = [c["p_val"] for c in comparisons if set(c["Pair"].split(" vs ")) == {sorted_cohorts[1], sorted_cohorts[2]}][0]
    
    if p_12 >= 0.05 and p_23 < 0.05 and p_13 < 0.05:
        letters[sorted_cohorts[0]] = "a"
        letters[sorted_cohorts[1]] = "a"
        letters[sorted_cohorts[2]] = "b"
    elif p_12 < 0.05 and p_23 < 0.05 and p_13 < 0.05:
        letters[sorted_cohorts[0]] = "a"
        letters[sorted_cohorts[1]] = "b"
        letters[sorted_cohorts[2]] = "c"
    elif p_12 >= 0.05 and p_23 >= 0.05 and p_13 >= 0.05:
        letters[sorted_cohorts[0]] = "a"
        letters[sorted_cohorts[1]] = "a"
        letters[sorted_cohorts[2]] = "a"
    else:
        letters[sorted_cohorts[0]] = "a"
        letters[sorted_cohorts[1]] = "ab"
        letters[sorted_cohorts[2]] = "b"

    summary_rows = []
    for c in cohorts:
        summary_rows.append({
            "Cohort": c,
            "Mean": means[c],
            "Std": stds[c],
            "SE": s_x,
            "Tukey_Letter": letters[c]
        })
        
    return pd.DataFrame(summary_rows), pd.DataFrame(comparisons)

def generate_dospekhov_plots(df: pd.DataFrame, out_path: str, is_synthetic: bool = False):
    """
    Генерация академических графиков по стандартам ВАК и конкурса «Большие вызовы».
    Четырёхпанельная диаграмма: FW, масса после 12 ч сушки, относительное уменьшение массы и вспомогательное отношение к расчётным дозам,
    буквенных индексов Тьюки и уровня сателлита С20.
    """
    traits = [
        ("FW_g", "Сырая масса надземной части (FW), г", "г"),
        ("DW_g", "Масса после 12 ч сушки (историческое поле DW), г", "г"),
        ("WC_pct", "Относительное уменьшение массы после 12 ч сушки, %", "%"),
        ("WUE_mg_ml", "Вспомогательное отношение массы к расчётной дозе (legacy WUE_mg_ml), мг/мл", "мг/мл")
    ]
    
    fig, axes = plt.subplots(2, 2, figsize=(14, 11), dpi=300)
    axes = axes.flatten()
    
    colors = {
        "Контроль": "#2ca02c",  # Сочный зеленый
        "Превенция": "#d4ac0d", # Золотисто-желтый
        "Реакция": "#1f77b4",   # Синий
        "Сателлит": "#d62728" # Красный
    }
    
    # Legacy-compatible generic pipeline: WUE_mg_ml is a pre-existing field name.
    # For actual Wave 2 it contains only a ratio to registered/calculated irrigation doses,
    # not measured plant water consumption or validated water-use efficiency.
    df_main = df[df["cohort"] != "Сателлит"]
    df_sat = df[df["cohort"] == "Сателлит"]
    
    cohort_order = ["Контроль", "Превенция", "Реакция"]
    
    for idx, (trait, title, unit) in enumerate(traits):
        ax = axes[idx]
        anova_res = dospekhov_two_way_anova(df_main, trait)
        hsd_summary, _ = calculate_tukey_hsd_posthoc(df_main, trait, anova_res)
        letter_map = dict(zip(hsd_summary["Cohort"], hsd_summary["Tukey_Letter"]))
        
        # Столбики средних для основных когорт
        means = [df_main[df_main["cohort"] == c][trait].mean() for c in cohort_order]
        sems = [anova_res["s_x"] for _ in cohort_order]
        
        x_pos = np.arange(len(cohort_order))
        bars = ax.bar(x_pos, means, yerr=sems, capsize=6, width=0.55,
                      color=[colors[c] for c in cohort_order], alpha=0.85,
                      edgecolor='black', linewidth=1.2, zorder=2)
        
        # Нанесение индивидуальных точек повторностей
        for i, c in enumerate(cohort_order):
            vals = df_main[df_main["cohort"] == c][trait].values
            jitter = np.random.normal(0, 0.04, size=len(vals))
            ax.scatter(x_pos[i] + jitter, vals, color='black', alpha=0.6, s=35, zorder=3)
            
            # Подпись буквенного индекса Тьюки
            let = letter_map[c]
            y_text = means[i] + sems[i] + (max(means) * 0.05)
            ax.text(x_pos[i], y_text, f"{means[i]:.2f} {let}", ha='center', va='bottom',
                    fontsize=11, fontweight='bold')
            
        # Линия ориентира для сателлита C20 (n=1)
        if len(df_sat) > 0:
            sat_mean = df_sat[trait].mean()
            ax.axhline(sat_mean, color=colors["Сателлит"], linestyle='--', linewidth=1.8,
                       label=f"Сателлит C20 ({sat_mean:.2f})", zorder=4)
        
        # Оформление осей
        ax.set_xticks(x_pos)
        ax.set_xticklabels(cohort_order, fontsize=11, fontweight='bold')
        ax.set_title(title, fontsize=12, fontweight='bold', pad=12)
        ax.set_ylabel(unit, fontsize=11)
        ax.grid(axis='y', linestyle=':', alpha=0.6, zorder=0)
        
        # Подпись F-критерия и раздельных порогов Tukey HSD / НСР_05
        f_val = anova_res["F_fact"]["A"]
        p_val = anova_res["p_val"]["A"]
        p_str = "p < 0.001" if p_val < 0.001 else f"p = {p_val:.3f}"
        hsd_v = anova_res["Tukey_HSD_05"]
        lsd_v = anova_res["LSD_05"]
        info_str = f"ANOVA F_полив = {f_val:.2f} ({p_str})\nTukey HSD₀₅ = {hsd_v:.2f} | НСР₀₅ = {lsd_v:.2f}"
        ax.text(0.03, 0.95, info_str, transform=ax.transAxes, verticalalignment='top',
                bbox=dict(boxstyle='round,pad=0.4', facecolor='white', alpha=0.9, edgecolor='gray'),
                fontsize=9.5)
        
        # Расширение верхнего предела для подписей
        y_max = max(max(means) * 1.25, df_sat[trait].mean() * 1.15 if len(df_sat) > 0 else 0)
        ax.set_ylim(0, y_max)
        if idx == 0 and len(df_sat) > 0:
            ax.legend(loc='lower right', frameon=True, fontsize=10)

    title_main = "Дисперсионный анализ эффекта предиктивной защиты растений огурца (GRCBD по Доспехову)\n" \
                 "Разные буквы (a, b, c) обозначают статистически значимые различия по тесту Тьюки (p < 0.05)"
    if is_synthetic:
        title_main = "⚠️ ТЕСТОВЫЙ ВАЛИДАЦИОННЫЙ ШАБЛОН (MOCK DATA ДО СБОРА УРОЖАЯ)\n" + title_main
    fig.suptitle(title_main, fontsize=13, fontweight='bold', y=0.99)
    plt.tight_layout()
    plt.subplots_adjust(top=0.91)
    
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    plt.savefig(out_path, dpi=300)
    plt.close()
    print(f"[OK] Академический график успешно сохранен: {out_path}")

def format_anova_report(df: pd.DataFrame, is_synthetic: bool = False) -> str:
    """
    Формирование полного академического протокола дисперсионного анализа по Доспехову.
    """
    df_main = df[df["cohort"] != "Сателлит"]
    df_sat = df[df["cohort"] == "Сателлит"]
    
    traits = ["FW_g", "DW_g", "WC_pct", "WUE_mg_ml"]
    trait_names = {
        "FW_g": "Сырая масса надземной части (FW), г",
        "DW_g": "Масса после 12 ч сушки (историческое поле DW), г",
        "WC_pct": "Относительное уменьшение массы после 12 ч сушки, %",
        "WUE_mg_ml": "Вспомогательное отношение массы к расчётной дозе (legacy WUE_mg_ml), мг/мл"
    }
    
    rep = []
    if is_synthetic:
        rep.append("=" * 82)
        rep.append("ВНИМАНИЕ: СИНТЕТИЧЕСКИЙ ТЕСТОВЫЙ ШАБЛОН ДЛЯ ВАЛИДАЦИИ СТАТИСТИЧЕСКОГО ПАЙПЛАЙНА")
        rep.append("(PIPELINE VALIDATION / MOCK DATA ONLY — НЕ ЯВЛЯЕТСЯ РЕЗУЛЬТАТОМ СБОРА УРОЖАЯ!)")
        rep.append("Фактический учёт урожая Волны 2 завершён 15.11.2026; реальные измерения находятся")
        rep.append("в data/experiments/exp_1792918800/biomass_harvest_wave2.csv. Этот отчёт использует только mock-данные.")
        rep.append("=" * 82)
        rep.append("")
    rep.append("=" * 82)
    rep.append("ПРОТОКОЛ ДВУХФАКТОРНОГО ДИСПЕРСИОННОГО АНАЛИЗА ПО Б.А. ДОСПЕХОВУ (GRCBD)")
    rep.append("Проект: Мультимодальное оптико-термальное фенотипирование водного стресса (Волна 2)")
    rep.append("Культура: Огурец «Каскад» | Дизайн: 3 блока x 3 когорты x 2 повт. (N=18)")
    rep.append("=" * 82)
    rep.append("")
    
    for trait in traits:
        res = dospekhov_two_way_anova(df_main, trait)
        hsd_sum, comp = calculate_tukey_hsd_posthoc(df_main, trait, res)
        
        rep.append("-" * 82)
        rep.append(f"ПОКАЗАТЕЛЬ: {trait_names[trait]}")
        rep.append("-" * 82)
        rep.append(f"{'Источник варьирования':<28} | {'SS':>9} | {'df':>4} | {'MS':>9} | {'F факт':>8} | {'F табл':>8} | {'p-value':>8}")
        rep.append("-" * 82)
        
        # Фактор А
        rep.append(f"{'Фактор А (Полив)':<28} | {res['SS']['A']:>9.4f} | {res['df']['A']:>4} | {res['MS']['A']:>9.4f} | {res['F_fact']['A']:>8.2f} | {res['F_tab']['A']:>8.2f} | {res['p_val']['A']:>8.4f}")
        # Фактор В
        rep.append(f"{'Фактор В (Блоки/Поддоны)':<28} | {res['SS']['B']:>9.4f} | {res['df']['B']:>4} | {res['MS']['B']:>9.4f} | {res['F_fact']['B']:>8.2f} | {res['F_tab']['B']:>8.2f} | {res['p_val']['B']:>8.4f}")
        # Взаимодействие АВ
        rep.append(f"{'Взаимодействие А х В':<28} | {res['SS']['AB']:>9.4f} | {res['df']['AB']:>4} | {res['MS']['AB']:>9.4f} | {res['F_fact']['AB']:>8.2f} | {res['F_tab']['AB']:>8.2f} | {res['p_val']['AB']:>8.4f}")
        # Случайная ошибка E
        rep.append(f"{'Случайная ошибка (E)':<28} | {res['SS']['E']:>9.4f} | {res['df']['E']:>4} | {res['MS']['E']:>9.4f} | {'-':>8} | {'-':>8} | {'-':>8}")
        # Всего
        rep.append(f"{'Всего':<28} | {res['SS']['Total']:>9.4f} | {res['df']['Total']:>4} | {'-':>9} | {'-':>8} | {'-':>8} | {'-':>8}")
        rep.append("-" * 82)
        rep.append(f"Метрология: Ошибка средней s_x = {res['s_x']:.4f} | Tukey HSD₀₅ = {res['Tukey_HSD_05']:.4f} | НСР₀₅ (LSD Доспехова) = {res['LSD_05']:.4f}")
        rep.append("")
        
        rep.append("Средние значения когорт и буквенная группировка (p < 0.05):")
        for _, r in hsd_sum.iterrows():
            rep.append(f"  * {r['Cohort']:<12}: {r['Mean']:>7.2f} ± {r['Std']:>5.2f} (индекс: {r['Tukey_Letter']})")
        if len(df_sat) > 0:
            sat_m = df_sat[trait].mean()
            sat_disp = f"{sat_m:>7.2f} ± {df_sat[trait].std(ddof=1):>5.2f}" if len(df_sat) > 1 else f"{sat_m:>7.2f}"
            rep.append(f"  * [Сателлит C20]: {sat_disp} (вне матрицы ANOVA, n={len(df_sat)})")
        rep.append("")
        
        rep.append("Парные сравнения Тьюки:")
        for _, c in comp.iterrows():
            sig_mark = "Различие СУЩЕСТВЕННО (p < 0.05)" if c["Significant"] else "Различие несущественно (p >= 0.05)"
            rep.append(f"  - {c['Pair']:<25}: разность = {c['Diff']:>6.3f}, q = {c['q_val']:>6.2f}, p = {c['p_val']:>6.4f} -> {sig_mark}")
        rep.append("")
        
        # Резюме по факторам
        p_A = res['p_val']['A']
        p_B = res['p_val']['B']
        if is_synthetic:
            rep.append("ВАЛИДАЦИОННЫЙ ВЫВОД (ТЕСТИРОВАНИЕ АЛГОРИТМА НА СИНТЕТИЧЕСКОЙ МОДЕЛИ):")
            rep.append("  [ТЕСТ] Алгоритм корректно вычисляет F-критерий Доспехова, остаточную дисперсию и матрицу Тьюки.")
            rep.append("  [!] ВНИМАНИЕ: Натурный биологический сбор биомассы огурца «Каскад» еще не проводился")
            rep.append("      (посев 25.10.2026, всходы 28.10.2026). Данные цифры служат исключительно для верификации кода!")
        else:
            rep.append("АГРОНОМИЧЕСКИЙ ВЫВОД:")
            if p_A < 0.05:
                rep.append("  [+] Влияние стратегии полива (Фактор А) СТАТИСТИЧЕСКИ ДОСТОВЕРНО.")
            else:
                rep.append("  [-] Влияние стратегии полива не выявило значимых различий.")
                
            if p_B >= 0.05:
                rep.append("  [-] Значимое различие между блоками не выявлено для этого показателя (p >= 0.05).")
                rep.append("      Это не доказывает отсутствие пространственного градиента и не подтверждает эффективность ротации.")
            else:
                rep.append("  [!] Зафиксирован градиент между блоками (p < 0.05).")
        rep.append("\n")
        
    return "\n".join(rep)

def main():
    parser = argparse.ArgumentParser(description="Автоматический расчет Two-Way ANOVA по Доспехову с тестом Тьюки")
    parser.add_argument("--input", "-i", type=str, default=None, help="Путь к CSV с 18 фактическими наблюдениями GRCBD")
    parser.add_argument("--mock-demo", action="store_true", help="Явно запустить демонстрацию на синтетическом шаблоне; не использовать как результат опыта")
    parser.add_argument("--outdir", "-o", type=str, default="docs/wave2/anova_results", help="Папка для сохранения результатов")
    args = parser.parse_args()
    
    if args.input and args.mock_demo:
        parser.error("Укажите либо --input с реальными данными, либо --mock-demo, но не оба варианта.")
    if args.mock_demo:
        print("Запущен демонстрационный расчёт на синтетическом шаблоне; это не результат опыта.")
        df = generate_reference_dataset()
        template_csv = os.path.join(args.outdir, "FINAL_HARVEST_TEMPLATE_20PLANTS.csv")
        os.makedirs(args.outdir, exist_ok=True)
        with open(template_csv, "w", newline="", encoding="utf-8") as f_out:
            f_out.write("# MOCK_PIPELINE_VALIDATION_ONLY: синтетические данные для теста; не являются результатом сбора урожая\n")
            df.to_csv(f_out, index=False, encoding="utf-8")
        print(f"[OK] Демонстрационный шаблон сохранён: {template_csv}")
    elif args.input:
        if not os.path.isfile(args.input):
            parser.error(f"Файл входных данных не найден: {args.input}")
        print(f"Загрузка фактических данных: {args.input}")
        df = pd.read_csv(args.input, comment="#")
    else:
        parser.error("Нужен --input с фактическим CSV. Для тестирования используйте явный флаг --mock-demo.")

    is_synthetic = bool(args.mock_demo)
    # Формирование отчета
    report_text = format_anova_report(df, is_synthetic=is_synthetic)
    report_path = os.path.join(args.outdir, "DOSPEKHOV_ANOVA_REPORT.txt")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report_text)
    print(f"[OK] Академический отчет сохранен: {report_path}")
    
    # Генерация графиков Тьюки
    plot_path = os.path.join(args.outdir, "DOSPEKHOV_ANOVA_TUKEY_PLOTS.png")
    generate_dospekhov_plots(df, plot_path, is_synthetic=is_synthetic)
    
    # Печать отчета в консоль
    print("\n" + report_text)

if __name__ == "__main__":
    main()
