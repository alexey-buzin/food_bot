"""Оценка жировой массы по сессиям обхватов (ОБХВАТЫ_МЕТОДИКА.md §4).

Сессия — замеры одного утра: участки талии, бёдра, шея (по 1–3 замера, берётся медиана) и вес.
Каждая формула даёт % жира; из него вычитается известное смещение μ_j; FM переносится по кривой Форбса
к весу точки привязки; все оценки (сессия × формула) объединяются обобщённым средним с ковариацией:

- индивидуальное отклонение формулы s_j — общее для всех сессий; между формулами r = 0,8 (одна опорная
  талия), 0,6 (разные участки), 0,5 (ИМТ против обхватов);
- неопределённость поправки τ_j — общая для всех сессий; между формулами r = 0,3;
- шум замера — якобиан формулы × σ участков, независим между сессиями;
- неопределённость C (Форбс) при переносе с другого веса.

Затем χ²-проверка разброса (поправка Бирге при χ²/df > 1) и нижняя граница σ = 3,5 п.п.
Реализовано только для мужчин (для женщин — bodyfat.combined_estimate).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

from . import bodyfat
from .constants import FORBES_C
from .forbes import ForbesCurve

FORBES_C_SD = 1.5

# Участки (канонические имена) и синонимы в файле замеров
SITE_ALIASES = {
    "талия_пупок": ("талия_пупок", "пупок", "waist_navel", "талия"),
    "талия_узкая": ("талия_узкая", "узкая", "waist_min", "талия_мин"),
    "талия_верх": ("талия_верх", "верх", "waist_upper"),
    "талия_подвздошная": ("талия_подвздошная", "подвздошная", "waist_iliac"),
    "бёдра": ("бёдра", "бедра", "hips", "hip"),
    "шея": ("шея", "neck"),
    "вес": ("вес", "weight", "weight_kg"),
}
_ALIAS_TO_SITE = {a: s for s, names in SITE_ALIASES.items() for a in names}

# Шум одного самозамера лентой и суточная вариация обхвата, см
TAPE_SD_CM = 1.0
DAY_SD_CM = 0.7
WEIGHT_SD_KG = 0.5          # вес на дату: суточный шум ряда
SPREAD_WARN_CM = 2.0        # размах трёх замеров больше — предупреждение

# Талия у пупка − самая узкая: априори для сессий без замера у пупка (моё допущение; уточняется по
# сессиям, где измерены оба участка; доп. σ на перенос разницы к другому весу)
NAVEL_MINUS_NARROW_PRIOR = (2.5, 2.0)
# Перенос разницы на другую сессию: «самая узкая» субъективна (размах замеров до 2,5 см) и меняется с весом
NAVEL_MINUS_NARROW_TRANSFER_SD = 2.0

# Пометки в comment, расширяющие шум участков талии (еда/вода в ЖКТ меняют обхват живота), см
WAIST_SITES = ("талия_пупок", "талия_узкая", "талия_верх", "талия_подвздошная")
NOT_FASTED_EXTRA_SD_CM = 1.0

MIN_SD_PP = bodyfat.MIN_COMBINED_SD


def weltman_male(waist_upper_cm: float, waist_navel_cm: float, weight_kg: float) -> float:
    """Weltman, Seip, Tran 1987 (мужчины ≥ 30 % жира): 0,31457·среднее двух талий − 0,10969·вес + 10,8336."""
    return 0.31457 * (waist_upper_cm + waist_navel_cm) / 2.0 - 0.10969 * weight_kg + 10.8336


def tran_weltman_male(waist_navel_cm: float, hips_cm: float, waist_iliac_cm: float, weight_kg: float) -> float:
    """Tran & Weltman 1988 (532 мужчины): −47,3718 + 0,5791·живот + 0,2519·бёдра + 0,2137·подвздошная − 0,3560·вес."""
    return (-47.371817 + 0.57914807 * waist_navel_cm + 0.25189114 * hips_cm
            + 0.21366088 * waist_iliac_cm - 0.35595404 * weight_kg)


@dataclass(frozen=True)
class Formula:
    name: str
    needs: tuple                 # участки (вес — участок «вес»)
    fn: Callable                 # fn(m: dict, height_cm, age) -> %
    mu: float                    # смещение формулы (формула − истина), п.п.
    tau: float                   # неопределённость μ, п.п.
    s: float                     # индивидуальное отклонение, п.п.
    family: str                  # опорный участок — для корреляций
    needs_age: bool = False


FORMULAS_MALE = (
    Formula("Navy", ("талия_пупок", "шея"), lambda m, h, a: bodyfat.navy_male(m["талия_пупок"], m["шея"], h),
            mu=-bodyfat.NAVY_MALE_BIAS_CORR, tau=1.25, s=3.5, family="пупок"),
    Formula("Army one-site", ("талия_пупок", "вес"),
            lambda m, h, a: bodyfat.army_one_site_male(m["талия_пупок"], m["вес"]),
            mu=-2.0, tau=2.0, s=3.5, family="пупок"),
    Formula("RFM", ("талия_подвздошная",), lambda m, h, a: bodyfat.rfm(h, m["талия_подвздошная"], False),
            mu=0.0, tau=2.0, s=3.8, family="подвздошная"),
    Formula("Weltman", ("талия_верх", "талия_пупок", "вес"),
            lambda m, h, a: weltman_male(m["талия_верх"], m["талия_пупок"], m["вес"]),
            mu=0.0, tau=2.5, s=3.5, family="пупок"),
    Formula("Tran–Weltman", ("талия_пупок", "бёдра", "талия_подвздошная", "вес"),
            lambda m, h, a: tran_weltman_male(m["талия_пупок"], m["бёдра"], m["талия_подвздошная"], m["вес"]),
            mu=0.0, tau=2.0, s=3.6, family="пупок"),
    Formula("Deurenberg (ИМТ)", ("вес",), lambda m, h, a: bodyfat.deurenberg(m["вес"], h, a, False),
            mu=0.0, tau=2.0, s=4.1, family="ИМТ", needs_age=True),
)


def _corr_s(f: Formula, g: Formula) -> float:
    if f.name == g.name:
        return 1.0
    if "ИМТ" in (f.family, g.family):
        return 0.5
    return 0.8 if f.family == g.family else 0.6


TAU_CORR = 0.3
# Общий для всех формул сдвиг «эталон/популяция» (UWW против DXA, выборка), п.п.; 0 — не учитывается
REF_SHIFT_SD = 0.0


@dataclass
class Session:
    date: date | None
    values: dict                  # участок → значение (медиана), см или кг
    sd: dict                      # участок → σ значения
    label: str = ""
    notes: list = field(default_factory=list)


@dataclass
class GirthEstimate:
    anchor_weight: float
    fat: float                    # FM при весе привязки, кг
    sd: float
    percent: float
    sd_percent: float
    sd_raw: float                 # σ до поправки Бирге и нижней границы, кг
    chi2: float
    df: int
    table: pd.DataFrame
    sessions: list
    notes: list

    @property
    def components(self) -> dict:
        return {f"{r.сессия}: {r.формула}": r["% (поправл.)"] for _, r in self.table.iterrows()}


# ---------------------------------------------------------------------------
# Ввод
# ---------------------------------------------------------------------------
def _site_sd(n: int) -> float:
    # медиана n самозамеров + суточная вариация
    tech = TAPE_SD_CM * (1.0 if n <= 1 else 1.2 / math.sqrt(n))
    return math.hypot(tech, DAY_SD_CM)


UNITS = {"вес": "кг", "рост": "см"}       # остальные участки — см
_IGNORED_COLS = ("time", "время", "unit", "ед", "единицы", "comment", "комментарий")


def read_sessions(path: str | Path) -> list[Session]:
    """CSV длинного формата: date[,time],site[,unit],value1[,value2,value3][,comment].

    Столбцы значений — value*/cm*/замер* (1–3 замера, берётся медиана); «вес» — кг, остальное — см.
    Участок «рост» читается, но не используется (рост — из config). Строки на «#» пропускаются.
    """
    text = Path(path).read_text(encoding="utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if len(lines) <= 1:
        return []
    import csv
    first = lines[0]
    sep = ";" if first.count(";") > first.count(",") else ","
    rows = [[c.strip() for c in r] for r in csv.reader(lines, delimiter=sep)]
    head = [h.lower() for h in rows[0]]
    i_date = next((head.index(k) for k in ("date", "дата") if k in head), None)
    i_site = next((head.index(k) for k in ("site", "участок") if k in head), None)
    if i_date is None or i_site is None:
        raise ValueError(f"{path}: нужны столбцы date и site")
    i_unit = next((head.index(k) for k in ("unit", "ед", "единицы") if k in head), None)
    i_comm = next((head.index(k) for k in ("comment", "комментарий") if k in head), None)
    not_fasted: set = set()
    val_idx = [i for i, h in enumerate(head) if h.startswith(("value", "cm", "замер"))]
    if not val_idx:
        raise ValueError(f"{path}: нет столбцов значений (value1…)")
    by_date: dict = {}
    for r in rows[1:]:
        r = r + [""] * (len(head) - len(r))
        d = _parse_date(r[i_date])
        name = r[i_site].lower()
        if name in ("рост", "height"):
            continue
        site = _ALIAS_TO_SITE.get(name)
        if site is None:
            raise ValueError(f"{path}: неизвестный участок «{r[i_site]}»; допустимы: {', '.join(SITE_ALIASES)}, рост")
        if i_unit is not None and r[i_unit]:
            want = UNITS.get(site, "см")
            if r[i_unit].lower().rstrip(".") not in (want, {"см": "cm", "кг": "kg"}[want]):
                raise ValueError(f"{path}: {d} {site}: единица «{r[i_unit]}», ожидается «{want}»")
        vals = [float(r[i].replace(",", ".")) for i in val_idx if r[i] != ""]
        if vals:
            by_date.setdefault(d, {}).setdefault(site, []).extend(vals)
            if i_comm is not None and "не натощак" in r[i_comm].lower():
                not_fasted.add((d, site))
    out = []
    for d in sorted(by_date):
        values, sd, notes = {}, {}, []
        for site, vals in by_date[d].items():
            values[site] = float(np.median(vals))
            if site == "вес":
                sd[site] = WEIGHT_SD_KG
            else:
                sd[site] = _site_sd(len(vals))
                if site in WAIST_SITES and (d, site) in not_fasted:
                    sd[site] = math.hypot(sd[site], NOT_FASTED_EXTRA_SD_CM)
                if len(vals) >= 2 and np.ptp(vals) > SPREAD_WARN_CM:
                    notes.append(f"{d}: {site} — размах замеров {np.ptp(vals):.1f} см (> {SPREAD_WARN_CM:.0f}); "
                                 "проверить положение ленты")
        if any((d, st) in not_fasted for st in WAIST_SITES):
            notes.append(f"{d}: не натощак — шум обхватов талии увеличен на {NOT_FASTED_EXTRA_SD_CM:.0f} см")
        out.append(Session(d, values, sd, label=str(d), notes=notes))
    return out


def _parse_date(s: str) -> date:
    s = s.strip()
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return pd.to_datetime(s, dayfirst=True).date()


def anchor_session(weight_kg: float, waist_cm: float | None, neck_cm: float | None, waist_site: str,
                   when: date | None) -> Session:
    """Замер из config (точка привязки). waist_site: пупок | узкая | неизвестно."""
    values, sd = {"вес": weight_kg}, {"вес": WEIGHT_SD_KG}
    site = {"пупок": "талия_пупок", "узкая": "талия_узкая", "неизвестно": "талия_неизвестно"}.get(
        (waist_site or "неизвестно").strip().lower())
    if site is None:
        raise ValueError(f"anchor_waist_site: пупок | узкая | неизвестно, получено «{waist_site}»")
    if waist_cm is not None:
        values[site], sd[site] = waist_cm, _site_sd(1)
    if neck_cm is not None:
        values["шея"], sd["шея"] = neck_cm, _site_sd(1)
    return Session(when, values, sd, label=f"{when or 'привязка'} (config)")


def navel_minus_narrow(sessions: list[Session]) -> tuple[float, float, str]:
    """Разница «талия у пупка − самая узкая» по сессиям, где есть оба замера; иначе априори."""
    d = [s.values["талия_пупок"] - s.values["талия_узкая"] for s in sessions
         if "талия_пупок" in s.values and "талия_узкая" in s.values]
    if not d:
        m, sd = NAVEL_MINUS_NARROW_PRIOR
        return m, sd, f"априори {m:.1f} ± {sd:.1f} см (нет сессий с обоими замерами)"
    m = float(np.mean(d))
    se = _site_sd(3) * math.sqrt(2) / math.sqrt(len(d))
    sd = math.hypot(se, NAVEL_MINUS_NARROW_TRANSFER_SD)
    return m, sd, f"по {len(d)} сессиям: {m:.1f} ± {sd:.1f} см"


def _complete_navel(s: Session, delta: tuple[float, float]) -> Session:
    """Если нет талии у пупка — восстанавливает её из самой узкой (или неизвестного уровня)."""
    if "талия_пупок" in s.values:
        return s
    m, sd = delta
    v, e = dict(s.values), dict(s.sd)
    if "талия_узкая" in v:
        v["талия_пупок"] = v["талия_узкая"] + m
        e["талия_пупок"] = math.hypot(e["талия_узкая"], sd)
    elif "талия_неизвестно" in v:          # где-то между узкой и пупком
        v["талия_пупок"] = v["талия_неизвестно"] + m / 2
        e["талия_пупок"] = math.hypot(e["талия_неизвестно"], sd, m / 2)
    else:
        return s
    return Session(s.date, v, e, s.label + " [пупок восстановлен]", list(s.notes))


# ---------------------------------------------------------------------------
# Объединение
# ---------------------------------------------------------------------------
def _age_at(birth: date | None, age: float | None, when: date | None) -> float | None:
    if birth is not None and when is not None:
        return (when - birth).days / 365.25
    return age


def _transport(W_k: float, F_k: float, W_a: float, C: float = FORBES_C) -> float:
    if abs(W_k - W_a) < 1e-9:
        return F_k
    return float(ForbesCurve(W_k, F_k, C).fat(W_a))


def estimate(sessions: list[Session], height_cm: float, anchor_weight: float, *, age: float | None = None,
             birth_date: date | None = None, formulas=FORMULAS_MALE, min_sd_pp: float = MIN_SD_PP
             ) -> GirthEstimate:
    if not sessions:
        raise ValueError("нет ни одной сессии замеров")
    delta = navel_minus_narrow(sessions)
    notes = [f"талия у пупка − самая узкая: {delta[2]}"]
    rows, J_rows = [], []
    used_sessions = []
    for s0 in sessions:
        s = _complete_navel(s0, delta[:2])
        notes += s.notes
        if "вес" not in s.values:
            notes.append(f"{s.label}: нет веса — сессия пропущена")
            continue
        a = _age_at(birth_date, age, s.date)
        sites = sorted(k for k in s.values)
        any_f = False
        for f in formulas:
            if any(n not in s.values for n in f.needs) or (f.needs_age and a is None):
                continue
            p = f.fn(s.values, height_cm, a)
            pc = p - f.mu
            W = s.values["вес"]
            Fk = pc * W / 100.0
            x = _transport(W, Fk, anchor_weight)
            # якобиан по участкам (через FM при весе привязки) — численно
            jac = {}
            for site in f.needs:
                h = 0.1
                v2 = dict(s.values); v2[site] += h
                p2 = f.fn(v2, height_cm, a) - f.mu
                W2 = v2["вес"]
                jac[site] = (_transport(W2, p2 * W2 / 100.0, anchor_weight) - x) / h
            dx_dp = (_transport(W, (pc + 0.1) * W / 100.0, anchor_weight) - x) / 0.1   # кг на п.п.
            dx_dC = (_transport(W, Fk, anchor_weight, FORBES_C + 0.1) - x) / 0.1
            rows.append(dict(сессия=s.label, формула=f.name, вес=W, **{"% (формула)": p, "% (поправл.)": pc},
                             **{"FM при привязке, кг": x}, _f=f, _dp=dx_dp, _dC=dx_dC, _sess=len(used_sessions)))
            J_rows.append((jac, s.sd))
            any_f = True
        if any_f:
            used_sessions.append(s)
    if not rows:
        raise ValueError("ни одна формула не применима: не хватает участков (см. ОБХВАТЫ_МЕТОДИКА.md §3)")
    n = len(rows)
    x = np.array([r["FM при привязке, кг"] for r in rows])
    S = np.zeros((n, n))
    for i, ri in enumerate(rows):
        fi = ri["_f"]
        for j, rj in enumerate(rows):
            fj = rj["_f"]
            k = ri["_dp"] * rj["_dp"]
            S[i, j] += k * _corr_s(fi, fj) * fi.s * fj.s
            S[i, j] += k * (1.0 if fi.name == fj.name else TAU_CORR) * fi.tau * fj.tau
            S[i, j] += k * REF_SHIFT_SD ** 2
            S[i, j] += ri["_dC"] * rj["_dC"] * FORBES_C_SD ** 2
            if ri["_sess"] == rj["_sess"]:        # шум замера — общий для формул одной сессии
                (ji, sd), (jj, _) = J_rows[i], J_rows[j]
                S[i, j] += sum(ji[st] * jj[st] * sd[st] ** 2 for st in ji if st in jj)
    Si = np.linalg.pinv(S)
    one = np.ones(n)
    w = Si @ one / (one @ Si @ one)
    est = float(w @ x)
    var = float(1.0 / (one @ Si @ one))
    r = x - est
    chi2 = float(r @ Si @ r)
    df = n - 1
    sd = math.sqrt(var)
    sd_raw = sd
    if df > 0 and chi2 / df > 1.0:
        sd *= math.sqrt(chi2 / df)
        notes.append(f"формулы расходятся сильнее ожидаемого (χ²/df = {chi2 / df:.2f}) → σ × {math.sqrt(chi2 / df):.2f}")
    floor = min_sd_pp / 100.0 * anchor_weight
    if sd < floor:
        notes.append(f"σ = {sd:.2f} кг ограничена снизу {floor:.1f} кг ({min_sd_pp} п.п.)")
        sd = floor
    if (w < 0).any():
        notes.append("отрицательный вес у " + ", ".join(
            f"{rows[i]['сессия']}: {rows[i]['формула']}" for i in np.flatnonzero(w < 0))
            + " — оценки сильно коррелированы; итог может выйти за пределы оценок формул")
    tab = pd.DataFrame([{k: v for k, v in rr.items() if not k.startswith("_")} for rr in rows])
    tab["вес в итоге"] = w
    return GirthEstimate(anchor_weight, est, sd, 100 * est / anchor_weight, 100 * sd / anchor_weight, sd_raw,
                         chi2, df, tab, used_sessions, notes)
