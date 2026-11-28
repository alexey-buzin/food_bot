"""Оценки жировой массы и ρ для окна.

Правило выбора оценок (решение пользователя 2026-10-14): берутся **все оценки с датой внутри окна**;
если таких нет — **последняя оценка до начала окна**. Оценки после конца окна не используются
(иначе прошлое окно «знало бы» будущее).

ρ по жировой массе F (ЭНЕРГИЯ_ПОТЕРЬ_И_ДОЛЯ_МЫШЦ.md §2, §7 — локальная энергия килограмма dES/dM):
    ρ = (ρF·F + ρL·C)/(F + C),  ρF = 9441, ρL ~ U(1100; 1816), C = 12,3 ± 3,2 кг.
F окна = (доля жира по отобранным оценкам, среднее с весами 1/σ²) × средний вес окна.

Неопределённость ρ — розыгрыши C, ρL и F. Ошибки оценок жира считаются **полностью коррелированными**
(одни и те же формулы обхватов с одной индивидуальной ошибкой — исследование 03), поэтому несколько
оценок не сужают σ: в розыгрыше у всех оценок одно и то же стандартное отклонение z.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from .constants import FORBES_C, FORBES_C_MIN, FORBES_C_SD, RHO_FAT, RHO_LEAN, RHO_LEAN_RANGE


@dataclass(frozen=True)
class FatEstimate:
    date: pd.Timestamp
    weight_kg: float
    fat_kg: float
    fat_sd_kg: float
    source: str = ""

    @property
    def share(self) -> float:
        return self.fat_kg / self.weight_kg

    @property
    def share_sd(self) -> float:
        return self.fat_sd_kg / self.weight_kg


def read_estimates(path: str | Path) -> list[FatEstimate]:
    """CSV: date,weight_kg,fat_kg,fat_sd_kg[,source]."""
    df = pd.read_csv(path, dtype={"source": str}, encoding="utf-8-sig")
    need = {"date", "weight_kg", "fat_kg", "fat_sd_kg"}
    if missing := need - set(df.columns):
        raise ValueError(f"{path}: нет столбцов {sorted(missing)}")
    out = []
    for r in df.itertuples(index=False):
        if not (r.fat_sd_kg > 0 and 0 < r.fat_kg < r.weight_kg):
            raise ValueError(f"{path}: неверная строка {r}")
        src = getattr(r, "source", "")
        out.append(FatEstimate(pd.Timestamp(r.date).normalize(), float(r.weight_kg), float(r.fat_kg),
                               float(r.fat_sd_kg), "" if pd.isna(src) else str(src)))
    return sorted(out, key=lambda e: e.date)


def from_girths(path: str | Path, height_cm: float, *, birth_date: date | None = None,
                weight: pd.Series | None = None) -> tuple[list[FatEstimate], list[str]]:
    """Оценка жира по каждой сессии обхватов (алгоритм исследования 03, код `tdee/girths.py`).

    Разница «пупок − узкая» берётся по всем сессиям; затем каждая сессия оценивается отдельно при своём весе.
    Сессия без веса берёт вес из ряда `weight` в тот же день; если его нет — пропускается.
    """
    try:
        from tdee import girths  # прежний пакет: только чтение, алгоритм исследования 03
    except ImportError:
        from .tdee import girths  # копия в боте: bot/energy/tdee

    sessions = girths.read_sessions(path)
    delta = girths.navel_minus_narrow(sessions)
    out, notes = [], []
    for s in sessions:
        if "вес" not in s.values:
            d = pd.Timestamp(s.date)
            w = weight.get(d) if weight is not None else None
            if w is None or pd.isna(w):
                notes.append(f"{s.date}: в сессии нет веса и в ряду веса нет этого дня — сессия пропущена")
                continue
            s = girths.Session(s.date, {**s.values, "вес": float(w)}, {**s.sd, "вес": girths.WEIGHT_SD_KG},
                               s.label, list(s.notes))
            notes.append(f"{s.date}: вес {w:.1f} кг взят из ряда веса")
        s = girths._complete_navel(s, delta[:2])
        ge = girths.estimate([s], height_cm, s.values["вес"], birth_date=birth_date)
        out.append(FatEstimate(pd.Timestamp(s.date), s.values["вес"], ge.fat, ge.sd, "обхваты (исследование 03)"))
    return out, notes


def select_estimates(estimates: list[FatEstimate], start, end) -> list[FatEstimate]:
    """Все оценки в [start, end]; если их нет — последняя до start; если и её нет — пусто."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    inside = [e for e in estimates if start <= e.date <= end]
    if inside:
        return inside
    before = [e for e in estimates if e.date < start]
    return before[-1:] if before else []


def rho_of_fat(F, C=FORBES_C, rho_lean=RHO_LEAN):
    F = np.asarray(F, float)
    return (RHO_FAT * F + rho_lean * C) / (F + C)


@dataclass
class RhoResult:
    rho: float                    # ккал/кг при центральных значениях
    sd: float                     # σ по розыгрышам
    draws: np.ndarray             # розыгрыши ρ (для слоя систематики)
    fat_kg: float                 # жир окна
    fat_sd_kg: float
    used: list[FatEstimate] = field(default_factory=list)


def rho_for_window(estimates: list[FatEstimate], start, end, mean_weight: float, *,
                   n_draws: int = 2000, seed: int = 0) -> RhoResult:
    used = select_estimates(estimates, start, end)
    if not used:
        raise ValueError(f"нет ни одной оценки жировой массы до {pd.Timestamp(end).date()}")
    w = np.array([1.0 / e.share_sd ** 2 for e in used])
    share = float(np.sum(w * [e.share for e in used]) / w.sum())
    share_sd = float(np.sum(w * [e.share_sd for e in used]) / w.sum())   # полная корреляция → σ не сужается
    F = share * mean_weight
    F_sd = share_sd * mean_weight
    rng = np.random.default_rng(seed)
    C = np.maximum(rng.normal(FORBES_C, FORBES_C_SD, n_draws), FORBES_C_MIN)
    rl = rng.uniform(*RHO_LEAN_RANGE, n_draws)
    Fd = np.clip(F + F_sd * rng.standard_normal(n_draws), 1.0, mean_weight - 1.0)
    draws = rho_of_fat(Fd, C, rl)
    return RhoResult(float(rho_of_fat(F)), float(draws.std(ddof=1)), draws, F, F_sd, used)
