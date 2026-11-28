"""Кривая Форбса: связь массы тела, жировой массы и энергии запасов.

По Форбсу dL/dF = C/F, откуда L(F) = L_a + C·ln(F/F_a) и W(F) = F + L(F).
Кривая задаётся одной точкой привязки (W_a, F_a) — например, весом и жировой массой
в день замера обхватов или DXA.

Энергия запасов относительно точки привязки:
    ES(W) = ρF·(F − F_a) + ρL·(L − L_a) = ρF·(F − F_a) + ρL·C·ln(F/F_a),
её производная по весу — локальная плотность энергии
    ρ(W) = dES/dW = (ρF·F + ρL·C)/(F + C).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .constants import FORBES_C, RHO_FAT, RHO_LEAN

_MIN_F = 0.5  # кг; ниже кривая теряет смысл


@dataclass(frozen=True)
class ForbesCurve:
    anchor_weight: float          # W_a, кг
    anchor_fat: float             # F_a, кг
    C: float = FORBES_C
    rho_fat: float = RHO_FAT
    rho_lean: float = RHO_LEAN

    def __post_init__(self):
        if not (0 < self.anchor_fat < self.anchor_weight):
            raise ValueError("жировая масса привязки должна быть в (0, вес)")
        if self.C <= 0:
            raise ValueError("C должно быть > 0")

    @property
    def anchor_lean(self) -> float:
        return self.anchor_weight - self.anchor_fat

    # --- прямые функции от F -------------------------------------------------
    def weight_of_fat(self, F):
        F = np.asarray(F, float)
        return F + self.anchor_lean + self.C * np.log(F / self.anchor_fat)

    def energy_of_fat(self, F):
        F = np.asarray(F, float)
        return (self.rho_fat * (F - self.anchor_fat)
                + self.rho_lean * self.C * np.log(F / self.anchor_fat))

    # --- обращение -------------------------------------------------------------
    def fat(self, W):
        """Жировая масса F(W) — численное обращение W(F) (Ньютон, W(F) монотонна)."""
        W = np.asarray(W, float)
        out = np.full(W.shape, np.nan)
        ok = np.isfinite(W)
        if not ok.any():
            return out
        w = W[ok]
        Fa, C = self.anchor_fat, self.C
        F = np.maximum(Fa + (w - self.anchor_weight) * Fa / (Fa + C), _MIN_F)  # линейное начало
        for _ in range(60):
            g = F + self.anchor_lean + C * np.log(F / Fa) - w
            step = g / (1.0 + C / F)
            F = np.maximum(F - step, _MIN_F)
            if np.all(np.abs(step) < 1e-10):
                break
        out[ok] = F
        return out

    def lean(self, W):
        return np.asarray(W, float) - self.fat(W)

    def stored_energy(self, W):
        """ES(W), ккал относительно точки привязки (NaN сохраняются)."""
        return self.energy_of_fat(self.fat(W))

    def local_rho(self, W):
        """ρ(W) = dES/dW, ккал/кг."""
        F = self.fat(W)
        return (self.rho_fat * F + self.rho_lean * self.C) / (F + self.C)

    def weight_of_energy(self, S):
        """Обратная к ES: вес, при котором энергия запасов равна S."""
        S = np.asarray(S, float)
        out = np.full(S.shape, np.nan)
        ok = np.isfinite(S)
        if not ok.any():
            return out
        s = S[ok]
        Fa, C = self.anchor_fat, self.C
        rho_a = (self.rho_fat * Fa + self.rho_lean * C) / (Fa + C)
        F = np.maximum(Fa + s / rho_a * Fa / (Fa + C), _MIN_F)
        for _ in range(60):
            g = self.rho_fat * (F - Fa) + self.rho_lean * C * np.log(F / Fa) - s
            step = g / (self.rho_fat + self.rho_lean * C / F)
            F = np.maximum(F - step, _MIN_F)
            if np.all(np.abs(step) < 1e-10):
                break
        out[ok] = self.weight_of_fat(F)
        return out

    def with_anchor_fat(self, F_a: float, C: float | None = None) -> "ForbesCurve":
        return ForbesCurve(self.anchor_weight, F_a, self.C if C is None else C,
                           self.rho_fat, self.rho_lean)


def fixed_share_energy(W, W_ref: float, lean_share: float,
                       rho_fat: float = RHO_FAT, rho_lean: float = RHO_LEAN):
    """ES при постоянной доле тощих тканей в изменении массы (сценарий чувствительности)."""
    rho = (1 - lean_share) * rho_fat + lean_share * rho_lean
    return rho * (np.asarray(W, float) - W_ref)
