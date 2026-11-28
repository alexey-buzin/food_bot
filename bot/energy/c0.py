"""С0 — простейшая модель: простая линейная регрессия веса за вычетом накопленного потребления
(АЛГОРИТМ_С_НУЛЯ.md §3а.4).

Допущения С0 (каждое снимается на следующих ступенях):
- расход E постоянен в окне;
- ρ постоянна в окне: ρ = (ρF·F + ρL·C)/(F + C) по жировой массе F из оценок состава тела
  (правило выбора — `composition.select_estimates`);
- весь вес — ткани: нет гликогена, воды, дня недели;
- шум веса независим между днями (на деле автокоррелирован → интервал «статистика» занижен, это С1);
- записанное потребление = истинное (B = 0): результат — расход в числах бота (T*). Истинный E = T* − B̄,
  слой B не реализован, пока не выбраны априори ошибки учёта (§3а.6, п. 3).

Пропуски (решения пользователя 2026-10-14, пропуски считаются случайными):
- **вес** не заполняется: день без веса просто не входит в регрессию;
- **питание** заполняется средним ближайшего записанного дня до и ближайшего после (дни после конца окна не
  используются; если соседа с одной стороны нет — единственный). Подряд идущие пропуски получают одно значение;
  заполненные дни не служат соседями другим.
- Ошибка заполнения e_m = EI_m − заполненное входит в интервал. При независимых днях с дисперсией σ²_EI:
  Var e_m = σ²_EI·(1 + Σ a²), Cov(e_m, e_m') = σ²_EI·Σ a·a' по общим соседям (a — вес соседа: ½ или 1).
  e_m сдвигает S_t для всех t > m, поэтому вклад в E: Var = wᵀ Σ_e w, w_m = Σ_{t > m} c_t, c — веса наклона МНК.
- σ²_EI — разброс записанного потребления за окно и `INTAKE_LOOKBACK` дней до него, со слабым априори
  (CV `INTAKE_CV_PRIOR`, `INTAKE_PRIOR_DF` псевдодней).
- σ² шума веса — по остаткам за вычетом вклада ошибок заполнения, со слабым априори (`NOISE_SD_PRIOR` кг,
  `NOISE_PRIOR_DF` псевдодней): при 3–5 взвешиваниях σ по остаткам ненадёжна. Квантиль — Стьюдента.

Модель: утром дня t вес y_t = a + (S_t − E·t)/ρ + шум, S_t = Σ_{start ≤ s < t} EI_s.
Тогда z_t = y_t − S_t/ρ = a − (E/ρ)·t + шум и E = −ρ·(наклон z по t) = (наклон S) − ρ·(наклон y).
Последняя форма линейна по ρ — по ней розыгрыши ρ сразу дают слой систематики.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

import numpy as np
import pandas as pd
from scipy import stats

from .composition import FatEstimate, rho_for_window

Z90 = stats.norm.ppf(0.95)
NOISE_SD_PRIOR, NOISE_PRIOR_DF = 0.5, 4.0      # кг; порядок дневных колебаний (КОЛЕБАНИЯ_ВЕСА_ДОЛЬШЕ_ДНЯ.md)
INTAKE_CV_PRIOR, INTAKE_PRIOR_DF = 0.25, 4.0   # разброс потребления по дням; у пользователя 0,20 (29.05–05.07)
INTAKE_LOOKBACK = 28                           # дней до окна для оценки σ_EI
MIN_WEIGHT_DAYS = 3


def fill_neighbors_detail(s: pd.Series, days: pd.DatetimeIndex, last: pd.Timestamp
                          ) -> tuple[np.ndarray, np.ndarray, list[tuple[pd.Timestamp, ...]]]:
    """Как `fill_neighbors`, но вместо счётчика — соседи каждого заполненного дня (даты записанных дней)."""
    obs = s[s.notna() & (s.index <= last)]
    vals = s.reindex(days).to_numpy(dtype=float, copy=True)
    filled = np.isnan(vals)
    nbs: list[tuple[pd.Timestamp, ...]] = []
    if obs.empty:
        return vals, filled, [()] * int(filled.sum())
    od = obs.index
    ov = obs.to_numpy(dtype=float)
    for i in np.flatnonzero(filled):
        k = od.searchsorted(days[i])             # первый день с данными ≥ days[i] (сам день пуст → > days[i])
        js = [j for j in (k - 1, k) if 0 <= j < len(ov)]
        nbs.append(tuple(od[j] for j in js))
        vals[i] = float(np.mean(ov[js]))
    return vals, filled, nbs


def fill_neighbors(s: pd.Series, days: pd.DatetimeIndex, last: pd.Timestamp) -> tuple[np.ndarray, np.ndarray, int]:
    """Значения на `days`; пропуск → среднее ближайшего дня с данными до и ближайшего после.

    Используются только дни ≤ `last` (конец окна). Если соседа с одной стороны нет — берётся единственный.
    Возвращает (значения, маска заполненных, сколько заполнено по одному соседу). Нет данных совсем — NaN.
    """
    vals, filled, nbs = fill_neighbors_detail(s, days, last)
    return vals, filled, sum(len(nb) == 1 for nb in nbs)


def fill_error_cov(nbs: list[tuple], var: float) -> np.ndarray:
    """Ковариация ошибок заполнения e = EI − заполненное при независимых днях с дисперсией `var`."""
    keys = {d: j for j, d in enumerate(sorted({d for nb in nbs for d in nb}))}
    A = np.zeros((len(nbs), len(keys)))
    for i, nb in enumerate(nbs):
        for d in nb:
            A[i, keys[d]] = 1.0 / len(nb)
    return var * (np.eye(len(nbs)) + A @ A.T)


def intake_var(kcal: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> tuple[float, int]:
    """σ²_EI: разброс записанного потребления за окно и INTAKE_LOOKBACK дней до него + слабое априори.

    Если там меньше 2 записей — вся история до конца окна. Возвращает (σ², число записей).
    """
    obs = kcal[(kcal.index >= start - pd.Timedelta(days=INTAKE_LOOKBACK)) & (kcal.index <= end)].dropna()
    if len(obs) < 2:
        obs = kcal[kcal.index <= end].dropna()
    k = len(obs)
    prior = (INTAKE_CV_PRIOR * float(obs.mean())) ** 2
    ss = float(((obs - obs.mean()) ** 2).sum()) if k > 1 else 0.0
    return (ss + INTAKE_PRIOR_DF * prior) / (max(k - 1, 0) + INTAKE_PRIOR_DF), k


@dataclass
class C0Fit:
    """Данные окна, по которым считалась оценка (для остатков и прогноза веса)."""
    days: pd.DatetimeIndex
    t: np.ndarray                  # номера дней окна с весом (0 … N−1)
    y: np.ndarray                  # вес в эти дни
    S: np.ndarray                  # S[t] = Σ_{start ≤ s < t} EI_s для всех дней окна (длина N)
    ei: np.ndarray                 # потребление дней start … end − 1 (пропуски заполнены)
    food_missing: np.ndarray       # номера заполненных дней питания (0 … N−2)
    cov_e: np.ndarray              # ковариация их ошибок заполнения, ккал²
    noise_var: float               # σ² шума веса, кг²
    noise_df: float
    rho_draws: np.ndarray

    def step(self, t: np.ndarray) -> np.ndarray:
        """H[i, j] = 1, если ошибка заполненного дня j входит в S дня t_i (день питания раньше t_i)."""
        return (self.food_missing[None, :] < np.asarray(t)[:, None]).astype(float)


@dataclass
class C0Result:
    start: pd.Timestamp
    end: pd.Timestamp
    window_days: int
    n_weight_missing: int          # дней окна без веса (в регрессию не входят)
    n_food_filled: int             # дней без записи питания (из входящих в суммы), заполненных
    reliable: bool                 # σ шума и σ_EI опираются на данные, а не в основном на априори
    mean_kcal: float               # среднее потребление по дням, входящим в суммы
    weight_slope_kg_wk: float
    rho: float
    rho_sd: float
    fat_kg: float                  # жир окна, по которому считалась ρ
    E: float                       # расход в числах бота (T*), ккал/д
    se_stat: float                 # статистика = √(шум² + заполнение²) (шум независим — занижено при автокорреляции)
    se_noise: float                # шум веса
    sd_food: float                 # ошибки заполнения пропусков питания
    sd_rho: float                  # систематика ρ
    sd_total: float                # √(стат² + ρ²); слой B не включён
    noise_sd_kg: float             # σ шума веса (с априори)
    intake_sd: float               # σ_EI по дням (с априори)
    ci90_low: float
    ci90_high: float
    fat_estimates_used: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    fit: C0Fit | None = field(default=None, repr=False, compare=False)

    def residuals(self) -> pd.Series:
        """Остатки веса в окне (кг) при центральной ρ; дни без веса — NaN."""
        f = self.fit
        zbar, b, tbar, _ = _line(f, self.rho)
        r = pd.Series(np.nan, index=f.days, name="resid")
        r.iloc[f.t] = f.y - f.S[f.t] / self.rho - (zbar + b * (f.t - tbar))
        return r

    def predict_weight(self, kcal: pd.Series, days) -> pd.DataFrame:
        """Вес, который модель предсказывает по оценке E и записанному потреблению («обратная» проверка).

        ŷ(τ) = z̄ + b·(τ − t̄) + S(τ)/ρ, τ — дней от начала окна (вне окна — вперёд и назад).
        Столбцы: pred; sd_line — прямая (шум веса + ошибки заполнения питания в окне); sd_rho — по розыгрышам ρ;
        noise_sd — σ шума одного дня; h — τ − t̄ (расстояние от середины дней с весом);
        food_filled — сколько дней питания между окном и днём заполнено (их ошибка в sd не входит).
        """
        f = self.fit
        days = pd.DatetimeIndex(days)
        S, nf = _cum_food(kcal, f, days)
        tau = np.asarray((days - f.days[0]).days, float)
        zbar, b, tbar, sxx = _line(f, self.rho)
        pred = zbar + b * (tau - tbar) + S / self.rho
        zd, bd, _, _ = _line(f, f.rho_draws)
        draws = zd[:, None] + bd[:, None] * (tau - tbar) + S / f.rho_draws[:, None]
        n = len(f.t)
        g = 1.0 / n + np.outer(tau - tbar, (f.t - tbar) / sxx)          # веса прогноза по дням с весом
        var = f.noise_var * (1.0 / n + (tau - tbar) ** 2 / sxx)
        if len(f.food_missing):
            # ошибка заполнения входит в z = y − S/ρ дней с весом и в S(τ) самого дня прогноза
            G = (g @ f.step(f.t) - f.step(np.clip(tau, 0, len(f.days) - 1))) / self.rho
            var = var + np.einsum("ij,jk,ik->i", G, f.cov_e, G)
        return pd.DataFrame({"pred": pred, "sd_line": np.sqrt(var), "sd_rho": draws.std(axis=0, ddof=1),
                             "noise_sd": self.noise_sd_kg, "h": tau - tbar, "food_filled": nf}, index=days)

    @property
    def noise_sd(self) -> float:
        return self.noise_sd_kg

    def to_dict(self) -> dict:
        d = asdict(replace(self, fit=None))
        d.pop("fit")
        d["fat_estimates_used"] = ", ".join(f"{e['date'].date()} ({e['fat_kg']:.1f} кг)"
                                            for e in d["fat_estimates_used"])
        d["notes"] = "; ".join(self.notes)
        return d


def _line(f: C0Fit, rho):
    """Прямая z = y − S/ρ по t: (среднее z, наклон, t̄, Sxx) для ρ (скаляр или массив розыгрышей)."""
    t = f.t.astype(float)
    tc = t - t.mean()
    sxx = float(tc @ tc)
    Sw = f.S[f.t]
    b_y, b_S = float(tc @ f.y) / sxx, float(tc @ Sw) / sxx
    rho = np.asarray(rho, float)
    zbar = f.y.mean() - Sw.mean() / rho
    b = b_y - b_S / rho
    return zbar, b, t.mean(), sxx


def _cum_food(kcal: pd.Series, f: C0Fit, days: pd.DatetimeIndex) -> tuple[np.ndarray, np.ndarray]:
    """S(день) от начала окна по записанному потреблению; до начала окна — со знаком минус.

    Внутри окна — ровно те значения, что видела модель; вне окна пропуски заполняются соседями.
    Возвращает (S, сколько дней питания между окном и днём заполнено).
    """
    start, end = f.days[0], f.days[-1]
    lo, hi = min(days.min(), start), max(days.max(), end)
    grid = pd.date_range(lo, hi, freq="D")
    ei, filled, _ = fill_neighbors(kcal, grid, hi)
    w = (grid >= start) & (grid < end)
    ei[w], filled[w] = f.ei, False
    i0 = grid.get_loc(start)
    cs = np.concatenate([[0.0], np.cumsum(ei)])          # cs[i] = Σ_{j<i} ei_j
    cf = np.concatenate([[0], np.cumsum(filled)])
    idx = grid.get_indexer(days)
    return cs[idx] - cs[i0], np.abs(cf[idx] - cf[i0])


def _ols_slope(x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """Наклон и его SE (МНК с постоянной)."""
    xc = x - x.mean()
    sxx = float(xc @ xc)
    b = float(xc @ (y - y.mean())) / sxx
    resid = y - y.mean() - b * xc
    df = len(x) - 2
    s2 = float(resid @ resid) / df if df > 0 else np.nan
    return b, float(np.sqrt(s2 / sxx))


def estimate_c0(daily: pd.DataFrame, estimates: list[FatEstimate], *, end=None, window_days: int = 28,
                account_fill: bool = True, n_rho_draws: int = 2000, seed: int = 0) -> C0Result:
    """Оценка С0 за окно из `window_days` дней, заканчивающееся `end` (по умолчанию — последний день с весом).

    daily — дневной ряд со столбцами kcal и weight (`data.build_daily`).
    account_fill=False — ошибки заполнения питания не учитываются (только для сравнения в проверках).
    """
    if window_days < 3:
        raise ValueError("окно должно быть не меньше 3 дней")
    if end is None:
        end = daily["weight"].last_valid_index()
        if end is None:
            raise ValueError("нет ни одного веса")
    end = pd.Timestamp(end)
    start = end - pd.Timedelta(days=window_days - 1)
    days = pd.date_range(start, end, freq="D")
    notes: list[str] = []

    yw = daily["weight"].reindex(days).to_numpy(float)
    t = np.flatnonzero(np.isfinite(yw))
    if len(t) < MIN_WEIGHT_DAYS:
        raise ValueError(f"в окне {start.date()}–{end.date()} меньше {MIN_WEIGHT_DAYS} дней с весом")
    y = yw[t]
    # питание дня end в веса окна не входит: S_t — сумма до вчера
    ei, ff, nbs = fill_neighbors_detail(daily["kcal"], days[:-1], end)
    if np.isnan(ei).any():
        raise ValueError(f"нет ни одной записи питания до {end.date()}")
    n_wm, n_ff = window_days - len(t), int(ff.sum())
    if n_wm:
        notes.append(f"вес: {n_wm} дн. без веса — не входят в регрессию")
    if n_ff:
        n1 = sum(len(nb) == 1 for nb in nbs)
        notes.append(f"питание: {n_ff} дн. заполнено средним соседних записанных дней"
                     + (f", из них {n1} — по одному соседу" if n1 else "")
                     + ("; ошибка заполнения входит в интервал" if account_fill else "; ошибка заполнения НЕ учтена"))

    S = np.concatenate([[0.0], np.cumsum(ei)])           # S[t] = Σ_{s<t} EI_s
    tw = t.astype(float)
    b_y, _ = _ols_slope(tw, y)
    b_S, _ = _ols_slope(tw, S[t])

    rr = rho_for_window(estimates, start, end, float(y.mean()), n_draws=n_rho_draws, seed=seed)
    rho = rr.rho
    E = b_S - rho * b_y

    # ошибки заполнения питания
    s2_ei, k_ei = intake_var(daily["kcal"], start, end)
    fm = np.flatnonzero(ff)
    cov_e = fill_error_cov(nbs, s2_ei) if (account_fill and len(fm)) else np.zeros((len(fm), len(fm)))
    fit = C0Fit(days, t, y, S, ei, fm, cov_e, np.nan, np.nan, rr.draws)
    tc = tw - tw.mean()
    sxx = float(tc @ tc)
    H = fit.step(t)
    w = H.T @ (tc / sxx)                                  # вклад ошибки каждого заполненного дня в наклон S
    var_food = float(w @ cov_e @ w)

    # шум веса: остатки минус ожидаемый вклад ошибок заполнения + слабое априори
    X = np.column_stack([np.ones_like(tw), tc])
    M = np.eye(len(t)) - X @ np.linalg.pinv(X)
    r = M @ (y - S[t] / rho)
    rss = float(r @ r)
    if len(fm):
        rss = max(rss - float(np.trace(M @ H @ cov_e @ H.T)) / rho ** 2, 0.0)
    df = len(t) - 2 + NOISE_PRIOR_DF
    s2_v = (rss + NOISE_PRIOR_DF * NOISE_SD_PRIOR ** 2) / df
    fit.noise_var, fit.noise_df = s2_v, df
    se_noise = rho * np.sqrt(s2_v / sxx)
    sd_food = np.sqrt(var_food)
    se = float(np.hypot(se_noise, sd_food))
    sd_rho = float(np.std(b_S - rr.draws * b_y, ddof=1))
    sd_tot = float(np.hypot(se, sd_rho))
    half = float(np.sqrt((stats.t.ppf(0.95, df) * se_noise) ** 2 + (Z90 * sd_food) ** 2 + (Z90 * sd_rho) ** 2))

    reliable = len(t) >= 5 and k_ei >= 5
    if not reliable:
        notes.append(f"мало данных (дней с весом {len(t)}, записей питания для σ_EI {k_ei}): "
                     "σ шума и/или σ_EI в основном из априори")
    if all(e.date < start for e in rr.used):
        notes.append(f"оценок жира в окне нет — взята последняя до окна ({rr.used[-1].date.date()})")
    notes.append("слой B (ошибка учёта) не включён: E — в числах бота")

    return C0Result(
        start=start, end=end, window_days=window_days, n_weight_missing=n_wm, n_food_filled=n_ff,
        reliable=bool(reliable), mean_kcal=float(ei.mean()), weight_slope_kg_wk=7 * b_y,
        rho=rho, rho_sd=rr.sd, fat_kg=rr.fat_kg, E=float(E), se_stat=se, se_noise=float(se_noise),
        sd_food=float(sd_food), sd_rho=sd_rho, sd_total=sd_tot, noise_sd_kg=float(np.sqrt(s2_v)),
        intake_sd=float(np.sqrt(s2_ei)), ci90_low=float(E - half), ci90_high=float(E + half),
        fat_estimates_used=list(rr.used), notes=notes, fit=fit)


def rolling_c0(daily: pd.DataFrame, estimates: list[FatEstimate], *, window_days: int = 28, step: int = 1,
               **kw) -> pd.DataFrame:
    """С0 для каждого дня с весом (через `step`), где окно помещается в ряд."""
    ends = daily.index[daily["weight"].notna()]
    ends = ends[ends >= daily.index[0] + pd.Timedelta(days=window_days - 1)][::step]
    rows = []
    for e in ends:
        try:
            rows.append(estimate_c0(daily, estimates, end=e, window_days=window_days, **kw).to_dict())
        except ValueError as exc:
            rows.append({"end": e, "notes": str(exc)})
    return pd.DataFrame(rows)
