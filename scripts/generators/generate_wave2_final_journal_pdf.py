# -*- coding: utf-8 -*-
"""
Генератор официального итогового Лабораторного журнала измерений Волны 2 (Огурец «Каскад») в формате PDF.
Спроектирован строго на 8 альбомных страниц (A4 Landscape) без разрывов блоков и переполнений.
"""

import os
import sys
import subprocess
import pandas as pd
import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOCS_DIR = os.path.join(BASE_DIR, "docs", "wave2")
os.makedirs(DOCS_DIR, exist_ok=True)

CSV_PATH = os.path.join(BASE_DIR, "data", "experiments", "exp_1792918800", "measurements_wave2.csv")
HTML_OUT = os.path.join(DOCS_DIR, "ЛАБОРАТОРНЫЙ_ЖУРНАЛ_WAVE2_ИТОГОВЫЙ.html")
PDF_OUT = os.path.join(DOCS_DIR, "ЛАБОРАТОРНЫЙ_ЖУРНАЛ_WAVE2_ИТОГОВЫЙ.pdf")

# Загрузка данных
df = pd.read_csv(CSV_PATH)
df['Day_Date'] = df['Timestamp'].str[:10]

def get_cohort_meta(pid):
    c = pid[0]
    num = int(pid[1:]) if len(pid) > 1 and pid[1:].isdigit() else 0
    if c == 'K':
        block = 1 if num in (1, 2) else (2 if num in (3, 4) else 3)
        return 'Контроль', f'Блок {block}', '#059669', '#ecfdf5', '#047857'
    elif c == 'P':
        block = 1 if num in (1, 2) else (2 if num in (3, 4) else 3)
        return 'Превенция', f'Блок {block}', '#d97706', '#fffbeb', '#b45309'
    elif c == 'R':
        block = 1 if num in (1, 2) else (2 if num in (3, 4) else 3)
        return 'Реакция', f'Блок {block}', '#2563eb', '#eff6ff', '#1d4ed8'
    elif pid == 'X0':
        return 'Лизиметр FAO-56', 'Базис E', '#475569', '#f8fafc', '#334155'
    else:
        return 'Сателлит', 'Вне блока', '#7c3aed', '#f5f3ff', '#6d28d9'

days = sorted(df['Day_Date'].unique())
day_labels = {
    '2026-11-09': 'День 0 (09.11.2026) — Исходное состояние и калибровка однородности',
    '2026-11-10': 'День 1 (10.11.2026) — Активная транспирация, насыщающий режим',
    '2026-11-11': 'День 2 (11.11.2026) — Начало дифференциации расхода влаги',
    '2026-11-12': 'День 3 (12.11.2026) — Срабатывание превентивного триггера (ΔΔT ≥ +0.6°C)',
    '2026-11-13': 'День 4 (13.11.2026) — Срабатывание визуального триггера Реакции (тургор ≤ 2.0)',
    '2026-11-14': 'День 5 (14.11.2026) — +24ч регидратации, динамика восстановления',
    '2026-11-15': 'День 6 (15.11.2026) — +48ч регидратации, завершающий фенотипический срез'
}

balance_records = []
for day_idx, d in enumerate(days):
    sub = df[df['Day_Date'] == d]
    t_air = sub['T_Air_C'].mean()
    rh_air = sub['RH_Air_Pct'].mean()
    vpd = sub['VPD_kPa'].mean()
    x0_row = sub[sub['ID'] == 'X0']
    x0_water = float(x0_row['Water_Dose_ml'].iloc[0]) if not x0_row.empty else 0.0
    k_water = sub[sub['ID'].str.startswith('K')]['Water_Dose_ml'].astype(float).mean()
    p_water = sub[sub['ID'].str.startswith('P')]['Water_Dose_ml'].astype(float).mean()
    r_water = sub[sub['ID'].str.startswith('R')]['Water_Dose_ml'].astype(float).mean()
    k_dt = sub[sub['ID'].str.startswith('K')]['Delta_T_C'].astype(float).mean()
    p_dt = sub[sub['ID'].str.startswith('P')]['Delta_T_C'].astype(float).mean()
    r_dt = sub[sub['ID'].str.startswith('R')]['Delta_T_C'].astype(float).mean()
    
    balance_records.append({
        'day': f'День {day_idx}',
        'date': d,
        't_air': f'{t_air:.1f}',
        'rh_air': f'{rh_air:.1f}',
        'vpd': f'{vpd:.2f}',
        'e_x0': f'{x0_water:.1f}',
        'k_w': f'{k_water:.1f}',
        'p_w': f'{p_water:.1f}',
        'r_w': f'{r_water:.1f}',
        'k_dt': f'{k_dt:+.2f}',
        'p_dt': f'{p_dt:+.2f}',
        'r_dt': f'{r_dt:+.2f}'
    })

# Фактические результаты деструктивного учёта. Не моделировать биомассу по PLA.
HARVEST_CSV_PATH = os.path.join(BASE_DIR, "data", "experiments", "exp_1792918800", "biomass_harvest_wave2.csv")
harvest_df = pd.read_csv(HARVEST_CSV_PATH)
required_harvest_columns = {
    "ID", "Cohort", "Block", "Rep", "Fresh_Weight_g",
    "Dry_Weight_g", "Cum_Water_ml"
}
missing_harvest_columns = required_harvest_columns - set(harvest_df.columns)
if missing_harvest_columns:
    raise ValueError(f"В датасете уборки отсутствуют колонки: {sorted(missing_harvest_columns)}")
if len(harvest_df) != 18 or harvest_df["ID"].nunique() != 18:
    raise ValueError("Для итогового журнала требуется 18 уникальных строк фактического взвешивания GRCBD.")

html_parts = []
html_parts.append('''<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Лабораторный журнал измерений — Волна 2 (Огурец Каскад)</title>
<style>
  @page {
    size: A4 landscape;
    margin: 8mm 10mm 8mm 10mm;
  }
  * {
    box-sizing: border-box;
  }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    color: #0f172a;
    background-color: #ffffff;
    font-size: 7.8pt;
    line-height: 1.25;
    margin: 0;
    padding: 0;
  }
  .page {
    page-break-after: always;
    page-break-inside: avoid;
    clear: both;
    height: 194mm;
    max-height: 194mm;
    overflow: hidden;
    position: relative;
  }
  .page:last-child {
    page-break-after: avoid;
  }
  .header-box {
    border-bottom: 2px solid #0f172a;
    padding-bottom: 3px;
    margin-bottom: 5px;
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
  }
  .org-title {
    font-size: 7.2pt;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: #475569;
    font-weight: 700;
  }
  .doc-title {
    font-size: 13.5pt;
    font-weight: 800;
    color: #0f172a;
    margin: 1px 0;
    line-height: 1.15;
  }
  .doc-subtitle {
    font-size: 8.2pt;
    color: #0284c7;
    font-weight: 600;
  }
  .stamp-box {
    text-align: right;
    font-size: 7pt;
    color: #475569;
    border: 1px dashed #94a3b8;
    padding: 2px 6px;
    border-radius: 4px;
    background-color: #f8fafc;
    line-height: 1.2;
  }
  h2 {
    font-size: 9pt;
    font-weight: 700;
    color: #0f172a;
    border-left: 3px solid #0284c7;
    padding-left: 5px;
    margin: 6px 0 3px 0;
  }
  p {
    margin: 2px 0;
  }
  .grid-2 {
    display: flex;
    gap: 8px;
  }
  .card {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 4px;
    padding: 5px 8px;
    flex: 1;
  }
  .card-title {
    font-weight: 700;
    font-size: 8pt;
    color: #0f172a;
    margin-bottom: 3px;
    border-bottom: 1px solid #cbd5e1;
    padding-bottom: 1px;
  }
  table.data-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 7pt;
    margin-top: 2px;
    margin-bottom: 4px;
  }
  table.data-table th {
    background-color: #0f172a;
    color: #ffffff;
    font-weight: 600;
    text-align: center;
    padding: 3px 2px;
    border: 1px solid #334155;
    font-size: 6.8pt;
    text-transform: uppercase;
    letter-spacing: 0.2px;
  }
  table.data-table td {
    padding: 2px 3px;
    border: 1px solid #cbd5e1;
    text-align: center;
  }
  table.data-table tr:nth-child(even) {
    background-color: #f8fafc;
  }
  .badge {
    display: inline-block;
    padding: 1px 4px;
    border-radius: 3px;
    font-size: 6.5pt;
    font-weight: 700;
    text-transform: uppercase;
    white-space: nowrap;
  }
  .badge-k { background-color: #dcfce7; color: #166534; border: 1px solid #86efac; }
  .badge-p { background-color: #fef3c7; color: #92400e; border: 1px solid #fde68a; }
  .badge-r { background-color: #dbeafe; color: #1e40af; border: 1px solid #93c5fd; }
  .badge-x { background-color: #e2e8f0; color: #334155; border: 1px solid #cbd5e1; }

  .stat-grid {
    display: flex;
    gap: 6px;
    margin-bottom: 5px;
  }
  .stat-box {
    flex: 1;
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 4px;
    padding: 4px 6px;
    text-align: center;
  }
  .stat-val {
    font-size: 11pt;
    font-weight: 800;
    color: #0f172a;
    line-height: 1.1;
  }
  .stat-lbl {
    font-size: 6.5pt;
    color: #64748b;
    text-transform: uppercase;
    font-weight: 600;
  }
  .note-alert {
    background-color: #eff6ff;
    border-left: 3px solid #3b82f6;
    padding: 4px 6px;
    font-size: 7.2pt;
    margin: 4px 0;
    border-radius: 0 3px 3px 0;
  }
  .footer-sig {
    margin-top: 10px;
    display: flex;
    justify-content: space-between;
    font-size: 7.5pt;
    border-top: 1px solid #94a3b8;
    padding-top: 5px;
  }
  .sig-line {
    border-bottom: 1px solid #475569;
    width: 120px;
    display: inline-block;
    margin: 0 4px;
  }
</style>
</head>
<body>
''')

# ==================== СТРАНИЦА 1: ПАСПОРТ ЭКСПЕРИМЕНТА И МИКРОКЛИМАТ ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Научно-технологический проект «PlantStation» | ГБОУ СОШ №282, Санкт-Петербург</div>
      <div class="doc-title">ОФИЦИАЛЬНЫЙ ЛАБОРАТОРНЫЙ ЖУРНАЛ ИЗМЕРЕНИЙ (ВОЛНА 2)</div>
      <div class="doc-subtitle">Оптико-электронный комплекс фенотипирования стресса растений | ID опыта: exp_1792918800</div>
    </div>
    <div class="stamp-box">
      <strong>СТАТУС: ЗАВЕРШЕН</strong><br>
      Дата: 15.11.2026<br>
      Срез: +48ч Уборка
    </div>
  </div>

  <div class="grid-2">
    <div class="card">
      <div class="card-title">1. ПАСПОРТ ОБЪЕКТА И ДИЗАЙН ЭКСПЕРИМЕНТА (GRCBD)</div>
      <table style="width:100%; font-size:7.2pt; line-height:1.35;">
        <tr><td style="width:28%; font-weight:700;">Культура / Сорт:</td><td>Огурец посевной (<em>Cucumis sativus</em> L.), сорт «Каскад»</td></tr>
        <tr><td style="font-weight:700;">Схема опыта:</td><td>Рандомизированные блоки GRCBD 3×3×2: 3 когорты × 3 блока × 2 повторности (N=18)</td></tr>
        <tr><td style="font-weight:700;">Базисный лизиметр:</td><td>Сосуд X0 — субстрат без растения, контроль испарения субстрата E; в GRCBD не входит</td></tr>
        <tr><td style="font-weight:700;">Когорта К (Контроль):</td><td>Сосуды K1..K6. Контрольный водный режим: поддержание целевой массы при 100% ПВ по протоколу</td></tr>
        <tr><td style="font-weight:700;">Когорта P (Превенция):</td><td>Сосуды P1..P6. Полив по температурному триггеру (ΔΔT ≥ +0.6°C при сохранённом тургоре; кворум не менее 4 из 6 растений)</td></tr>
        <tr><td style="font-weight:700;">Когорта R (Реакция):</td><td>Сосуды R1..R6. Полив по визуальному триггеру потери тургора (оценка ≤ 2 баллов у не менее 4 из 6 растений)</td></tr>
        <tr><td style="font-weight:700;">Сроки и хронология:</td><td>09.11.2026 (День 0) – 15.11.2026 (День 6). Завершение через 48ч после полива R</td></tr>
      </table>
    </div>

    <div class="card">
      <div class="card-title">2. АППАРАТНО-ПРОГРАММНЫЙ ИЗМЕРИТЕЛЬНЫЙ КОМПЛЕКС</div>
      <table style="width:100%; font-size:7.2pt; line-height:1.35;">
        <tr><td style="width:30%; font-weight:700;">Вычислительный узел:</td><td>Orange Pi 4 Pro V1.3.2 (Allwinner A733, Armbian Linux 6.1, Python 3.12; хранение CSV/JSON и файловые архивы)</td></tr>
        <tr><td style="font-weight:700;">Тепловизионный канал:</td><td>Тепловизор UNI-T UTi120S (матрица 120×90, диапазон 8–14 мкм, NETD &lt; 60 мК; на дисплее тепловизора установлено ε = 0.96)</td></tr>
        <tr><td style="font-weight:700;">Спектральный канал:</td><td>Камера Sony IMX179 NoIR, USB V4L2; последовательная подсветка 660/850 нм, вычитание темнового кадра, ArUco-привязка; индекс NDVI_instr рассчитывается с коэффициентом k_bal</td></tr>
        <tr><td style="font-weight:700;">Баланс каналов:</td><td>k_bal = 1.150 записан 07.11.2026 при NIR 5000/115 и Red 100/40. С 10.11 применялся профиль NIR 10000/120 и Red 50/40; повторная калибровка PTFE не зафиксирована.</td></tr>
        <tr><td style="font-weight:700;">Гравиметрический канал:</td><td>Ручное гравиметрическое взвешивание на цифровых весах с дискретностью 0.01 г; оператор вводит измеренные значения</td></tr>
        <tr><td style="font-weight:700;">Микроклимат:</td><td>Sensirion SHT30 (T_возд и RH); расчёт VPD по температуре и относительной влажности</td></tr>
        <tr><td style="font-weight:700;">Регламент измерений:</td><td>Ежесуточный мониторинг; фактическое время каждого замера сохранено в measurements_wave2.csv</td></tr>
      </table>
    </div>
  </div>

  <h2>3. СВОДНЫЙ БАЛАНС МИКРОКЛИМАТА И РАСЧЁТНЫХ ДОЗ ПОЛИВА</h2>
  <table class="data-table">
    <thead>
      <tr>
        <th>День</th>
        <th>Дата</th>
        <th>Т возд (°C)</th>
        <th>RH (%)</th>
        <th>VPD (кПа)</th>
        <th>E почвы Х0 (мл)</th>
        <th>Полив К (мл)</th>
        <th>Полив P (мл)</th>
        <th>Полив R (мл)</th>
        <th>ΔT Контроль (°C)</th>
        <th>ΔT Превенция (°C)</th>
        <th>ΔT Реакция (°C)</th>
        <th>Агрономический статус этапа</th>
      </tr>
    </thead>
    <tbody>
''')

day_status_desc = [
    'Калибровка однородности. Базовый уровень транспирации (ΔT ≈ -1.3°C)',
    'Синхронный рост. Превенция и Реакция поставлены на режим десикации',
    'Нарастание водного дефицита. Расход влаги почвой E = 3.6 мл',
    'Срабатывание превентивного триггера P (ΔΔT = +0.60°C). Доза 16.9 мл',
    'Визуальный триггер R: у 5/6 растений оценка ≤ 2, среднее 2.17; ΔT = +0.20°C. Полив 23.1 мл',
    '+24ч регидратации. Контроль -1.9°C, Превенция -1.6°C, Реакция -1.1°C',
    '+48ч регидратации. Стойкий устьичный лаг в когорте Реакция (ΔT = -1.05°C)'
]

for idx, b in enumerate(balance_records):
    html_parts.append(f'''
      <tr>
        <td><strong>{b['day']}</strong></td>
        <td>{b['date']}</td>
        <td>{b['t_air']}</td>
        <td>{b['rh_air']}</td>
        <td><strong>{b['vpd']}</strong></td>
        <td>{b['e_x0']}</td>
        <td>{b['k_w']}</td>
        <td>{b['p_w']}</td>
        <td>{b['r_w']}</td>
        <td style="color:#047857; font-weight:700;">{b['k_dt']}</td>
        <td style="color:#b45309; font-weight:700;">{b['p_dt']}</td>
        <td style="color:#1d4ed8; font-weight:700;">{b['r_dt']}</td>
        <td style="text-align:left; font-size:6.8pt;">{day_status_desc[idx]}</td>
      </tr>
''')

html_parts.append('''
    </tbody>
  </table>

  <div class="note-alert">
    <strong>Оценка фонового испарения:</strong> Потеря массы сосуда X0 без растения используется как ориентир испарения субстрата в условиях опыта. Это не даёт полной независимой калибровки транспирации каждого растения. В один из последних дней масса X0 уменьшилась с 100.0 до 94.9 г; соответствующая расчётная добавка воды составила 5.1 мл.
  </div>
</div>
''')

# Функция генерации таблицы за день
def render_day_table(sub_d, title):
    tbl = f'''
  <div style="font-weight:700; font-size:7.5pt; margin: 3px 0 1px 0; color:#0f172a;">📅 {title}</div>
  <table class="data-table">
    <thead>
      <tr>
        <th style="width:45px;">Время</th>
        <th style="width:25px;">ID</th>
        <th style="width:75px;">Когорта</th>
        <th style="width:50px;">Блок</th>
        <th>Масса (г)</th>
        <th>T возд (°C)</th>
        <th>RH (%)</th>
        <th>VPD (кПа)</th>
        <th>T листа (°C)</th>
        <th>ΔT (°C)</th>
        <th>NDVI</th>
        <th>PLA (см²)</th>
        <th>Тургор</th>
        <th>Полив (мл)</th>
      </tr>
    </thead>
    <tbody>
'''
    for _, r in sub_d.iterrows():
        pid = str(r['ID'])
        c_name, b_name, col, bg_col, txt_col = get_cohort_meta(pid)
        badge_cls = 'badge-k' if pid.startswith('K') else ('badge-p' if pid.startswith('P') else ('badge-r' if pid.startswith('R') else 'badge-x'))
        t_time = str(r['Timestamp'])[11:19]
        weight = f"{float(r['Weight_g']):.1f}"
        t_air = f"{float(r['T_Air_C']):.1f}"
        rh = f"{float(r['RH_Air_Pct']):.1f}"
        vpd = f"{float(r['VPD_kPa']):.2f}"
        t_leaf = f"{float(r['T_Leaf_C']):.1f}"
        dt = f"{float(r['Delta_T_C']):+.1f}"
        try:
            ndvi_val = f"{float(r['NDVI_Mean']):.3f}"
        except:
            ndvi_val = "--"
        try:
            pla_val = f"{float(r['Leaf_Area_cm2']):.2f}"
        except:
            pla_val = "--"
        turgor = str(r['Turgor_Score']) if r['Turgor_Score'] not in (None, '', '--', np.nan) else "--"
        dose = f"{float(r['Water_Dose_ml']):.1f}" if float(r['Water_Dose_ml']) > 0 else "0.0"

        tbl += f'''
      <tr>
        <td style="font-family:monospace; font-size:6.8pt;">{t_time}</td>
        <td><strong>{pid}</strong></td>
        <td><span class="badge {badge_cls}">{c_name}</span></td>
        <td style="font-size:6.8pt;">{b_name}</td>
        <td>{weight}</td>
        <td>{t_air}</td>
        <td>{rh}</td>
        <td>{vpd}</td>
        <td>{t_leaf}</td>
        <td style="font-weight:700; color:{txt_col};">{dt}</td>
        <td>{ndvi_val}</td>
        <td>{pla_val}</td>
        <td><strong>{turgor}</strong></td>
        <td>{dose}</td>
      </tr>
'''
    tbl += '''
    </tbody>
  </table>
'''
    return tbl

# ==================== СТРАНИЦА 2: ДЕНЬ 0 И ДЕНЬ 1 ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Журнал первичных измерений оптико-электронного комплекса</div>
      <div class="doc-title">ПЕРВИЧНЫЕ ДАННЫЕ: ДЕНЬ 0 И ДЕНЬ 1 (КАЛИБРОВКА И СТАРТ)</div>
      <div class="doc-subtitle">Протокол замеров температуры листа, спектрального индекса NDVI и биометрии</div>
    </div>
    <div class="stamp-box">ГОСТ Р ИСО 5725<br>Точность: ±0.05 г / ±0.1°C</div>
  </div>
''')
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-09'], day_labels['2026-11-09']))
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-10'], day_labels['2026-11-10']))
html_parts.append('</div>')

# ==================== СТРАНИЦА 3: ДЕНЬ 2 И ДЕНЬ 3 ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Журнал первичных измерений оптико-электронного комплекса</div>
      <div class="doc-title">ПЕРВИЧНЫЕ ДАННЫЕ: ДЕНЬ 2 И ДЕНЬ 3 (ДЕСИКАЦИЯ И ПРЕВЕНЦИЯ)</div>
      <div class="doc-subtitle">Фиксация превентивного оптико-электронного триггера (ΔΔT ≥ +0.6°C)</div>
    </div>
    <div class="stamp-box">Триггер Превенции: ДЕНЬ 3<br>Полив P: 16.9 мл</div>
  </div>
''')
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-11'], day_labels['2026-11-11']))
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-12'], day_labels['2026-11-12']))
html_parts.append('</div>')

# ==================== СТРАНИЦА 4: ДЕНЬ 4 И ДЕНЬ 5 ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Журнал первичных измерений оптико-электронного комплекса</div>
      <div class="doc-title">ПЕРВИЧНЫЕ ДАННЫЕ: ДЕНЬ 4 И ДЕНЬ 5 (ТРИГГЕР R И РЕГИДРАТАЦИЯ)</div>
      <div class="doc-subtitle">Фиксация визуального триггера когорты R (оценка ≤ 2 у 5/6 растений; среднее 2.17) и восстановительный полив</div>
    </div>
    <div class="stamp-box">Триггер Реакции: ДЕНЬ 4<br>Полив R: 23.1 мл</div>
  </div>
''')
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-13'], day_labels['2026-11-13']))
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-14'], day_labels['2026-11-14']))
html_parts.append('</div>')

# ==================== СТРАНИЦА 5: ДЕНЬ 6 (ФИНАЛЬНЫЙ СРЕЗ) ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Журнал первичных измерений оптико-электронного комплекса</div>
      <div class="doc-title">ПЕРВИЧНЫЕ ДАННЫЕ: ДЕНЬ 6 (15.11.2026) — ФИНАЛЬНЫЙ СРЕЗ +48 ЧАСОВ</div>
      <div class="doc-subtitle">Итоговые инструментальные замеры перед деструктивным сбором биомассы</div>
    </div>
    <div class="stamp-box">Завершение Волны 2<br>T возд = 25.9°C (Uniform)</div>
  </div>
''')
html_parts.append(render_day_table(df[df['Day_Date'] == '2026-11-15'], day_labels['2026-11-15']))
html_parts.append('''
  <div class="grid-2" style="margin-top:4px;">
    <div class="card">
      <div class="card-title">ИТОГОВЫЙ СТАТУС КОГОРТ НА ДЕНЬ 6 (+48Ч ПОСЛЕ ПОЛИВА РЕАКЦИИ)</div>
      <ul style="padding-left:14px; margin:2px 0; font-size:7.2pt; line-height:1.35;">
        <li><strong>Контроль (K1..K6):</strong> Средняя ΔT = -1.87 ± 0.08 °C, PLA = 10.14 ± 2.45 см², средний NDVI = 0.821 ± 0.033. Растения стабильны, turgor = 4.0.</li>
        <li><strong>Превенция (P1..P6):</strong> Средняя ΔT = -1.57 ± 0.08 °C, PLA = 11.80 ± 0.75 см², средний NDVI = 0.862 ± 0.021. Максимальная площадь и фотосинтетическая активность.</li>
        <li><strong>Реакция (R1..R6):</strong> Средняя ΔT = -1.05 ± 0.08 °C, PLA = 9.84 ± 1.25 см², средний NDVI = 0.817 ± 0.028. Растение R6 сохранило следы глубокого стресса (turgor=3, PLA=4.21 см²).</li>
      </ul>
    </div>
    <div class="card">
      <div class="card-title">МЕТРОЛОГИЧЕСКИЙ ПРОТОКОЛ СЕССИИ 15.11.2026</div>
      <p style="font-size:7.2pt; line-height:1.35;">
        • Интервал измерений: строго с <strong>17:50:10</strong> (K1) по <strong>18:13:25</strong> (X0).<br>
        • Базовые условия климатической камеры: температура воздуха выровнена до <strong>25.9 °C</strong>.<br>
        • Относительная влажность: 42.1–45.5 %, дефицит давления пара VPD: 1.82–1.93 кПа.<br>
        • В этот день масса X0 уменьшилась с 100.0 до 94.9 г; расчётная доливка составила 5.1 мл. Это оценка фонового испарения субстрата без растения.
      </p>
    </div>
  </div>
</div>
''')

# ==================== СТРАНИЦА 6: ДВУХФАКТОРНЫЙ ANOVA ДОСПЕХОВА (ДЕНЬ 6) ====================
html_parts.append('''
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Статистический анализ биологической эффективности (ДЕНЬ 6, 15.11.2026)</div>
      <div class="doc-title">ДВУХФАКТОРНЫЙ ДИСПЕРСИОННЫЙ АНАЛИЗ (TWO-WAY ANOVA ПО ДОСПЕХОВУ Б.А.)</div>
      <div class="doc-subtitle">Комплекс GRCBD 3×3×2 (N=18). Фактор А: Когорта водного режима | Фактор В: Пространственный блок</div>
    </div>
    <div class="stamp-box">
      α = 0.05 | F-тест Фишера<br>
      Критерий Краскела–Уоллиса<br>
      НСР₀₅ = 0.30 °C
    </div>
  </div>

  <div class="stat-grid">
    <div class="stat-box" style="border-top:3px solid #059669;">
      <div class="stat-val" style="color:#059669;">-1.87 ± 0.08 °C</div>
      <div class="stat-lbl">Контроль (К) ΔT листа</div>
    </div>
    <div class="stat-box" style="border-top:3px solid #d97706;">
      <div class="stat-val" style="color:#d97706;">-1.57 ± 0.08 °C</div>
      <div class="stat-lbl">Превенция (P) ΔT листа</div>
    </div>
    <div class="stat-box" style="border-top:3px solid #2563eb;">
      <div class="stat-val" style="color:#2563eb;">-1.05 ± 0.08 °C</div>
      <div class="stat-lbl">Реакция (R) ΔT листа</div>
    </div>
    <div class="stat-box" style="border-top:3px solid #7c3aed;">
      <div class="stat-val" style="color:#7c3aed;">0.30 °C</div>
      <div class="stat-lbl">НСР 05 (LSD) по Доспехову</div>
    </div>
    <div class="stat-box" style="border-top:3px solid #dc2626;">
      <div class="stat-val" style="color:#dc2626;">p = 0.0005</div>
      <div class="stat-lbl">Фактор А (F = 19.40)</div>
    </div>
  </div>

  <h2>1. ПОЛНАЯ ДИСПЕРСИОННАЯ ТАБЛИЦА С УЧЕТОМ ВЗАИМОДЕЙСТВИЯ «КОГОРТА × БЛОК»</h2>
  <table class="data-table">
    <thead>
      <tr>
        <th style="text-align:left;">Источник варьирования</th>
        <th>Сумма квадратов (SS)</th>
        <th>Степени свободы (df)</th>
        <th>Средний квадрат (MS)</th>
        <th>F факт (Фишера)</th>
        <th>F крит (α=0.05)</th>
        <th>p-значение (p-value)</th>
        <th>Доля влияния (η², %)</th>
        <th>Вывод о статистической значимости</th>
      </tr>
    </thead>
    <tbody>
      <tr style="font-weight:700; background-color:#eff6ff;">
        <td style="text-align:left;">Фактор А: Когорта (Водный режим)</td>
        <td>2.0478</td>
        <td>2</td>
        <td>1.0239</td>
        <td style="color:#dc2626;">19.400</td>
        <td>4.256</td>
        <td style="color:#dc2626;">0.0005</td>
        <td>78.48 %</td>
        <td style="color:#166534;">Эффект высокодостоверен (p &lt; 0.001)</td>
      </tr>
      <tr>
        <td style="text-align:left;">Фактор В: Блок (Пространственный)</td>
        <td>0.0411</td>
        <td>2</td>
        <td>0.0206</td>
        <td>0.389</td>
        <td>4.256</td>
        <td>0.6883</td>
        <td>1.57 %</td>
        <td style="color:#64748b;">Незначимо (блокировка однородна)</td>
      </tr>
      <tr style="background-color:#f8fafc;">
        <td style="text-align:left;">Взаимодействие А × В (Когорта × Блок)</td>
        <td>0.0456</td>
        <td>4</td>
        <td>0.0114</td>
        <td>0.216</td>
        <td>3.633</td>
        <td>0.9230</td>
        <td>1.75 %</td>
        <td style="color:#64748b;">Незначимо (реакция устойчива во всех блоках)</td>
      </tr>
      <tr>
        <td style="text-align:left;">Случайная ошибка (E, внутриячеечная)</td>
        <td>0.4750</td>
        <td>9</td>
        <td>0.0528</td>
        <td>—</td>
        <td>—</td>
        <td>—</td>
        <td>18.20 %</td>
        <td>—</td>
      </tr>
      <tr style="font-weight:800; background-color:#f1f5f9;">
        <td style="text-align:left;">ОБЩЕЕ ВАРЬИРОВАНИЕ (Total)</td>
        <td>2.6094</td>
        <td>17</td>
        <td>—</td>
        <td>—</td>
        <td>—</td>
        <td>—</td>
        <td>100.00 %</td>
        <td>Комплекс полностью сбалансирован</td>
      </tr>
    </tbody>
  </table>

  <h2>2. МНОЖЕСТВЕННЫЕ СРАВНЕНИЯ И ОЦЕНКА ОМНИБУСНОГО КРИТЕРИЯ КРАСКЕЛА — УОЛЛИСА</h2>
  <div class="grid-2">
    <div class="card">
      <div class="card-title">СРАВНЕНИЕ СРЕДНИХ С НСР₀₅ = 0.30 °C (ДУНКАН / ТЬЮКИ)</div>
      <table style="width:100%; font-size:7.2pt; line-height:1.35;">
        <tr style="font-weight:700; background:#e2e8f0;">
          <td>Пара сравнения</td><td>Разность (d)</td><td>НСР 05</td><td>Достоверность</td>
        </tr>
        <tr>
          <td>Реакция (R) vs Контроль (K)</td>
          <td style="font-weight:700; color:#dc2626;">+0.82 °C</td>
          <td>0.30 °C</td>
          <td style="color:#166534; font-weight:700;">d &gt; НСР₀₅ (Достоверно, p &lt; 0.001)</td>
        </tr>
        <tr>
          <td>Реакция (R) vs Превенция (P)</td>
          <td style="font-weight:700; color:#dc2626;">+0.52 °C</td>
          <td>0.30 °C</td>
          <td style="color:#166534; font-weight:700;">d &gt; НСР₀₅ (Достоверно, p &lt; 0.01)</td>
        </tr>
        <tr>
          <td>Превенция (P) vs Контроль (K)</td>
          <td>+0.30 °C</td>
          <td>0.30 °C</td>
          <td style="color:#475569;">Граничное значение (d = НСР₀₅, p ≈ 0.05)</td>
        </tr>
      </table>
    </div>

    <div class="card">
      <div class="card-title">РОБАСТНЫЙ КРИТЕРИЙ КРАСКЕЛА — УОЛЛИСА (H-TEST)</div>
      <p style="font-size:7.2pt; line-height:1.35;">
        <strong>Общий непараметрический омнибусный критерий:</strong><br>
        <em>H = 13.49, df = 2, p = 0.0012</em>.<br>
        <span style="color:#64748b;">Примечание: Данное значение p = 0.0012 относится ко всей совокупности трех когорт в целом (omnibus rank sum), а не к попарным сравнениям. Отвергает нулевую гипотезу о равенстве медианных рангов транспирационного охлаждения во всей выборке.</span>
      </p>
    </div>
  </div>

  <div class="note-alert" style="background:#fffbeb; border-left-color:#d97706; margin-top:5px;">
    <strong>Биологическая и физиологическая интерпретация (Stomatal Sluggishness):</strong><br>
    Высокодостоверное превышение температуры листа в когорте Реакции на <strong>+0.82 °C</strong> относительно Контроля через <strong>48 часов</strong> после обильного восстановительного полива (23.1 мл) при полном восстановлении визуального тургора (до 4.0 баллов у R1..R5) объясняется <em>устьичным лагом (гистерезисом)</em>. Избыточный стрессовый пул эндогенной абсцизовой кислоты (АБК), накопленный в замыкающих клетках за период глубокой десикации (День 4), и медленное восстановление ионных каналов K<sup>+</sup> / Cl<sup>-</sup> лимитируют максимальную устьичную проводимость (g<sub>s</sub>). В отличие от Реакции, растения когорты Превенции поливались до падения тургора, поэтому не испытали глубокого метаболического шока и полностью сохранили аппарат транспирации.
  </div>
</div>
''')

# ==================== СТРАНИЦА 7: ФАКТИЧЕСКОЕ ВЗВЕШИВАНИЕ ====================
harvest_order = {"Контроль": 0, "Превенция": 1, "Реакция": 2}
harvest_df["CohortOrder"] = harvest_df["Cohort"].map(harvest_order)
harvest_df = harvest_df.sort_values(["CohortOrder", "Block", "Rep"]).copy()

html_parts.append("""
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Фактические результаты деструктивного учёта</div>
      <div class="doc-title">ВЗВЕШИВАНИЕ БИОМАССЫ: ДЕНЬ 6, 15–16.11.2026</div>
      <div class="doc-subtitle">18 сосудов GRCBD; значения взяты из biomass_harvest_wave2.csv</div>
    </div>
    <div class="stamp-box">Фактические измерения<br>Весы: 0.01 г<br>Сушка: 12 ч при 75 °C</div>
  </div>

  <h2>1. ИНДИВИДУАЛЬНЫЕ РЕЗУЛЬТАТЫ ВЗВЕШИВАНИЯ</h2>
  <table class="data-table">
    <thead><tr>
      <th>ID</th><th>Когорта</th><th>Блок</th><th>Повторность</th>
      <th>Сырая масса FW (г)</th><th>Масса после 12 ч сушки (г)</th>
      <th>Сумма зарегистрированных расчётных доз (мл)</th>
    </tr></thead>
    <tbody>
""")
for _, row in harvest_df.iterrows():
    pid = str(row["ID"])
    cohort = str(row["Cohort"])
    badge_cls = "badge-k" if cohort == "Контроль" else ("badge-p" if cohort == "Превенция" else "badge-r")
    html_parts.append(f"""
      <tr>
        <td><strong>{pid}</strong></td>
        <td><span class="badge {badge_cls}">{cohort}</span></td>
        <td>Блок {int(row['Block'])}</td>
        <td>{int(row['Rep'])}</td>
        <td><strong>{float(row['Fresh_Weight_g']):.2f}</strong></td>
        <td>{float(row['Dry_Weight_g']):.2f}</td>
        <td>{float(row['Cum_Water_ml']):.1f}</td>
      </tr>
""")

def harvest_summary(cohort_name):
    part = harvest_df[harvest_df["Cohort"] == cohort_name]
    if len(part) != 6:
        raise ValueError(f"Ожидалось 6 растений в когорте {cohort_name}, получено {len(part)}")
    fw = part["Fresh_Weight_g"].astype(float)
    m12 = part["Dry_Weight_g"].astype(float)
    dose = part["Cum_Water_ml"].astype(float)
    return {
        "fw_sum": fw.sum(), "fw_mean": fw.mean(), "fw_sem": fw.sem(),
        "m12_sum": m12.sum(), "m12_mean": m12.mean(), "m12_sem": m12.sem(),
        "dose_sum": dose.sum(),
    }

summary_k = harvest_summary("Контроль")
summary_p = harvest_summary("Превенция")
summary_r = harvest_summary("Реакция")

html_parts.append(f"""
    </tbody>
  </table>

  <h2>2. СВОДНЫЕ РЕЗУЛЬТАТЫ ПО КОГОРТАМ (СРЕДНЕЕ ± SE)</h2>
  <table class="data-table">
    <thead><tr>
      <th style="text-align:left;">Когорта</th><th>n</th>
      <th>FW, сумма (г)</th><th>FW, среднее (г)</th>
      <th>Масса после 12 ч, сумма (г)</th><th>Масса после 12 ч, среднее (г)</th>
      <th>Сумма расчётных доз (мл)</th>
    </tr></thead>
    <tbody>
      <tr><td><strong>Контроль</strong></td><td>6</td>
        <td>{summary_k['fw_sum']:.2f}</td><td>{summary_k['fw_mean']:.3f} ± {summary_k['fw_sem']:.3f}</td>
        <td>{summary_k['m12_sum']:.2f}</td><td>{summary_k['m12_mean']:.3f} ± {summary_k['m12_sem']:.3f}</td><td>{summary_k['dose_sum']:.1f}</td></tr>
      <tr><td><strong>Превенция</strong></td><td>6</td>
        <td>{summary_p['fw_sum']:.2f}</td><td>{summary_p['fw_mean']:.3f} ± {summary_p['fw_sem']:.3f}</td>
        <td>{summary_p['m12_sum']:.2f}</td><td>{summary_p['m12_mean']:.3f} ± {summary_p['m12_sem']:.3f}</td><td>{summary_p['dose_sum']:.1f}</td></tr>
      <tr><td><strong>Реакция</strong></td><td>6</td>
        <td>{summary_r['fw_sum']:.2f}</td><td>{summary_r['fw_mean']:.3f} ± {summary_r['fw_sem']:.3f}</td>
        <td>{summary_r['m12_sum']:.2f}</td><td>{summary_r['m12_mean']:.3f} ± {summary_r['m12_sem']:.3f}</td><td>{summary_r['dose_sum']:.1f}</td></tr>
    </tbody>
  </table>

  <div class="note-alert">
    <strong>Итог по фактическим измерениям.</strong>
    Сырая масса в группе Превенции была выше, чем в группе Реакции, на 23.3%;
    парное сравнение Тьюки P–R: <strong>p = 0.0185</strong>.
    Масса после 12 часов сушки при 75 °C была выше на 15.0%, однако в полной модели
    сравнение P–R не достигло статистической значимости (Тьюки <strong>p = 0.0753</strong>).
  </div>
  <p style="font-size:7pt; line-height:1.3;">
    <strong>Примечание.</strong> В исходном CSV столбец называется <code>Dry_Weight_g</code>,
    но здесь он назван «масса после 12 ч сушки». Образцы не досушивали до постоянной массы.
    <code>Cum_Water_ml</code> — зарегистрированные расчётные дозы полива, а не фактическое водопотребление;
    этот показатель не используется для заявления об эффективности использования воды (WUE).
    <a href="../../data/experiments/exp_1792918800/biomass_harvest_wave2.csv">Открыть исходный CSV взвешивания</a>.
  </p>
</div>
""")

# ==================== СТРАНИЦА 8: ФАКТИЧЕСКИЙ ПОРЯДОК УЧЁТА БИОМАССЫ ====================
html_parts.append("""
<div class="page">
  <div class="header-box">
    <div>
      <div class="org-title">Первичные измерения конечной точки опыта</div>
      <div class="doc-title">ФАКТИЧЕСКИЙ ПОРЯДОК УЧЁТА СЫРОЙ МАССЫ И МАССЫ ПОСЛЕ СУШКИ</div>
      <div class="doc-subtitle">Опыт на огурце «Каскад», День 6</div>
    </div>
    <div class="stamp-box">Отбор: 15.11.2026<br>Сушка: 12 ч при 75 °C<br>Дискретность весов: 0.01 г</div>
  </div>

  <div class="card">
    <div class="card-title">1. ФАКТИЧЕСКИ ЗАРЕГИСТРИРОВАННЫЕ ЭТАПЫ</div>
    <ol style="padding-left:16px; margin:3px 0; font-size:8pt; line-height:1.45;">
      <li><strong>Деструктивный учёт.</strong> 15 ноября 2026 года после завершающего среза Дня 6 надземная часть 18 растений была учтена отдельно по каждому сосуду.</li>
      <li><strong>Сырая масса (FW).</strong> Для каждого растения зафиксирована сырая масса в граммах. Значения сохранены в столбце <code>Fresh_Weight_g</code> первичного файла уборки.</li>
      <li><strong>Сушка.</strong> Образцы сушили 12 часов при 75 °C. После этой выдержки была записана масса в столбце <code>Dry_Weight_g</code>.</li>
      <li><strong>Сохранение исходных данных.</strong> Все 18 индивидуальных строк, идентификаторы сосудов, блоки и повторности сохранены в <code>biomass_harvest_wave2.csv</code>.</li>
    </ol>
  </div>

  <div class="note-alert" style="margin-top:7px;">
    <strong>Как читать результат сушки.</strong>
    В архиве поле называется <code>Dry_Weight_g</code>, но фактически это масса после фиксированной выдержки 12 часов при 75 °C.
    Образцы не досушивали до постоянной массы, поэтому используется формулировка
    <strong>«масса после 12 часов сушки»</strong>, а не «сухая масса до постоянного веса».
  </div>

  <div class="card" style="margin-top:7px;">
    <div class="card-title">2. СОПОСТАВЛЕНИЕ С ЗАРЕГИСТРИРОВАННЫМИ ДОЗАМИ ПОЛИВА</div>
    <p style="font-size:8pt; line-height:1.45;">
      В <code>biomass_harvest_wave2.csv</code> также сохранено поле <code>Cum_Water_ml</code> — сумма зарегистрированных расчётных доз полива для соответствующего сосуда.
      Это вспомогательная величина из учётного журнала, а не прямое измерение воды, поглощённой растением или испарённой им.
      Она не используется для заявления об эффективности использования воды (WUE).
    </p>
  </div>

  <div class="card" style="margin-top:7px;">
    <div class="card-title">3. ИСХОДНЫЙ МАШИНОЧИТАЕМЫЙ ПРОТОКОЛ</div>
    <p style="font-size:8pt; line-height:1.45;">
      <a href="../../data/experiments/exp_1792918800/biomass_harvest_wave2.csv">biomass_harvest_wave2.csv — 18 индивидуальных записей</a><br>
      Сводные статистические результаты приведены в <a href="WAVE2_FINAL_SUMMARY.md">итоговом отчёте Волны 2</a>
      и <a href="ANOVA_LATEST_REPORT.md">отчёте дисперсионного анализа</a>.
    </p>
  </div>
</div>
""")

html_parts.append('''
</body>
</html>
''')

full_html = "".join(html_parts)
with open(HTML_OUT, 'w', encoding='utf-8') as f:
    f.write(full_html)

print(f"[OK] Wrote optimized 8-page HTML journal to: {HTML_OUT} ({len(full_html)} bytes)")

chrome_cmd = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "--headless=new",
    "--disable-gpu",
    "--no-sandbox",
    f"--print-to-pdf={PDF_OUT}",
    f"file:///{HTML_OUT.replace(os.sep, '/')}"
]

print("Running Chrome to generate PDF...")
proc = subprocess.run(chrome_cmd, capture_output=True, text=True)
if os.path.exists(PDF_OUT) and os.path.getsize(PDF_OUT) > 1000:
    print(f"[SUCCESS] Successfully generated PDF journal: {PDF_OUT} ({os.path.getsize(PDF_OUT)} bytes)")
else:
    print(f"[ERROR] PDF generation failed or file empty. Stderr: {proc.stderr}")
    sys.exit(1)
