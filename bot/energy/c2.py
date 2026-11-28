"""С2 — основная модель: пространство состояний, фильтр Калмана и сглаживание (АЛГОРИТМ_С_НУЛЯ.md §3а.2, §3а.4).

Утро дня t (натощак), еда дня t переходит в утро t + 1 (граница суток бота 04:00):

  y_t = M_t + v_t + k·x_t + g·u_t + d_{дн(t)} + e_t
  M_{t+1} = M_t + (EI_t − E_t)/ρ                       (+ ошибка заполнения пропуска питания)
  E_{t+1} = E_t + ε_m·(M_{t+1} − M_t) + w_t,  w ~ N(0, q²)
  v_{t+1} = φ·v_t + η_t                                 (AR(1), маргинальная σ_ar)

- M — тканевая масса; E — расход в числах бота (T*), слой B не включён (как в С0);
- x_t = (C̄_t − C_ref)/100 — сглаженные углеводы до вчера включительно (τ сут), k — кг на 100 г/д (гликоген, Г1,
  ГЛИКОГЕН_И_ВОДА.md §10); u_t = (EI_{t−1} − EI_ref)/100 — потребление вчера, g — кг на 100 ккал сверх тканей
  (кишечник/вода, Д6); C_ref, EI_ref — средние окна: важны изменения внутри окна, уровень уходит в M;
- d — день недели, сумма 0: d = d₀ + Z·δ, d₀ — мужской рисунок Turicchi 2020 (НЕДЕЛЬНЫЙ_ЦИКЛ.md §5), δ ~ N(0, 0,2²);
- e_t — белый шум (весы, однодневные колебания), v_t — многодневные колебания (вода, кишечник).

k, g, δ — постоянные состояния с априори: их неопределённость входит в интервал E сама. Гиперпараметры
(σ_e, σ_ar, φ, q, τ) — максимум правдоподобия с априори (MAP); их неопределённость в интервал не входит (это С3).
Каждое слагаемое отключается флагом `C2Options` — версии сравниваются проверками (validate.py).

Оцениваемые величины (§3а.1):
- E (= Ē_окно) — средний расход за дни start … end − 1 (как у С0): накопитель A_{t+1} = A_t + E_t в состоянии,
  поэтому его фильтрованная оценка в конце окна уже использует все данные окна;
- E_now — расход в последний день (фильтрованный).

ρ — как у С0 (`composition.rho_for_window`), постоянна в окне. σ по ρ — производная E по ρ × σ_ρ.
Энергия самого гликогена (ρG·ΔG, ≈ 10 ккал/д) не учитывается.

Пропуски: вес — день без веса просто без наблюдения; питание — заполнение соседями, как у С0
(`c0.fill_neighbors_detail`), дисперсия ошибки заполнения добавляется как шум перехода M (корреляции ошибок
соседних заполненных дней не учитываются). Пропуск питания длиннее `max_fill_days` дней подряд (если задан) —
разрыв: M в эти дни не связана балансом энергии (большой шум перехода M, без связи с E), дни разрыва не входят
в среднее E окна. Так окно может накрывать месяц без учёта питания (цели бота: окно из N дней с данными).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

import numpy as np
import pandas as pd
from scipy import optimize

from .c0 import MIN_WEIGHT_DAYS, Z90, fill_error_cov, fill_neighbors, fill_neighbors_detail, intake_var
from .composition import FatEstimate, rho_for_window

# Априори (кг на 100 г/д углеводов; кг на 100 ккал вчера; день недели — % веса)
CARB_K_PRIOR = (0.4, 0.3)          # нормальное приближение логнормального: медиана 0,35, 90 % 0,12–1,0
GUT_PRIOR = (0.0, 0.05)
DOW_PRIOR_PCT = np.array([0.26, 0.06, -0.08, -0.13, -0.16, -0.12, 0.17])   # пн … вс, Turicchi 2020, мужчины
DOW_PRIOR_SD = 0.2
EPS_MASS = 15.0                    # ккал/д на кг тканей (§3.3: γF, γL, δ Hall при F₀ = 30)
TAUS = (1.0, 2.0, 3.0)             # сут, сглаживание углеводов
CARB_HISTORY = 21                  # дней углеводов до окна для сглаживания
# Гиперпараметры: медиана и σ логарифма (логнормальные априори)
SIGMA_E_PRIOR = (0.25, 0.7)        # кг; без AR(1) — SIGMA_E_ALONE
SIGMA_E_ALONE = (0.45, 0.7)
SIGMA_AR_PRIOR = (0.3, 0.7)
PHI_PRIOR = (0.0, 1.5)             # логит φ: медиана 0,5
Q_PRIOR = (10.0, 1.0)              # ккал/д за √сут: адаптация ≈ 100 ккал/д за 2–4 нед
M_PRIOR_SD, E_PRIOR_SD = 10.0, 2000.0
PREDICT_DRAWS = 15                 # розыгрышей гиперпараметров для прогноза веса
BURN_IN = 2                        # первые взвешивания окна — без остатков (диффузное начало)
BREAK_VAR_KG2 = 25.0               # кг² за день разрыва (длинного пропуска питания): M фактически свободна

_Z = np.linalg.qr(np.vstack([np.ones(7), np.eye(7)[:6]]).T)[0][:, 1:]   # 7×6, ортонормированный, сумма 0


@dataclass(frozen=True)
class C2Options:
    """По умолчанию — версия С2-8, выбранная на месяце разработки 29.05–05.07 (АЛГОРИТМ_С_НУЛЯ.md §3а.9;
    доработка отложена, что пересмотреть — там же):
    гликоген ухудшил прогноз веса, день недели при учтённой еде вчера дал малый выигрыш — оба выключены."""
    ar1: bool = True
    glycogen: bool = False
    gut: bool = True
    weekday: bool = False
    mass: bool = True
    q_fixed: float | None = None   # None — q по данным

    @property
    def name(self) -> str:
        on = [n for n, f in (("AR1", self.ar1), ("гликоген", self.glycogen), ("кишечник", self.gut),
                              ("день недели", self.weekday), ("масса", self.mass)) if f]
        return "С2[" + ", ".join(on) + (f", q={self.q_fixed:g}" if self.q_fixed is not None else "") + "]"


@dataclass
class _Layout:
    ar1: bool
    glycogen: bool
    gut: bool
    weekday: bool

    def __post_init__(self):
        i = 3
        self.v = i if self.ar1 else None
        i += self.ar1
        self.k = i if self.glycogen else None
        i += self.glycogen
        self.g = i if self.gut else None
        i += self.gut
        self.d = i if self.weekday else None
        i += 6 * self.weekday
        self.n = i

    M, E, A = 0, 1, 2


@dataclass
class _Inputs:
    """Входы на сетке дней (утро t; еда дня t — в переход t → t + 1)."""
    days: pd.DatetimeIndex
    y: np.ndarray                  # вес (NaN — нет наблюдения)
    ei: np.ndarray                 # еда дня t, t = 0 … T−2
    fill_var: np.ndarray           # дисперсия ошибки заполнения еды дня t, ккал²
    in_window: np.ndarray          # еда дня t входит в среднее E окна
    brk: np.ndarray                # день t — разрыв (длинный пропуск питания)
    x: np.ndarray                  # (C̄_t − C_ref)/100
    u: np.ndarray                  # (EI_{t−1} − EI_ref)/100
    dow: np.ndarray
    d0: np.ndarray                 # априорный рисунок дня недели, кг (по дням сетки)
    m0: float
    e0: float


def _smooth_carbs(carbs: np.ndarray, tau: float) -> np.ndarray:
    """C̄ утром дня i по углеводам дней < i: экспоненциальное сглаживание (a = 1 − e^{−1/τ})."""
    a = 1.0 - np.exp(-1.0 / tau)
    out = np.empty(len(carbs) + 1)
    out[0] = carbs[0]
    for i, c in enumerate(carbs):
        out[i + 1] = out[i] + a * (c - out[i])
    return out


@dataclass
class _Data:
    """Всё, что нужно, чтобы собрать входы на любой сетке (окно — для оценки, шире — для прогноза)."""
    start: pd.Timestamp
    end: pd.Timestamp
    kcal: pd.Series                # записанное потребление (весь ряд; в оценку — только до end)
    carbs: pd.Series | None
    weight: pd.Series              # вес окна
    ei_win: np.ndarray             # еда дней start … end − 1, заполненная (как у С0)
    fill_var_win: np.ndarray
    s2_ei: float
    ei_ref: float
    mean_weight: float
    brk_win: np.ndarray | None = None   # дни питания окна, попавшие в разрыв

    def inputs(self, lo: pd.Timestamp, hi: pd.Timestamp, tau: float, last_known: pd.Timestamp) -> _Inputs:
        """Сетка lo … hi; вес наблюдается только в окне; еда вне окна заполняется соседями до `last_known`."""
        days = pd.date_range(lo, hi, freq="D")
        T = len(days)
        food_days = days[:-1]
        ei, filled, _ = fill_neighbors(self.kcal, food_days, last_known)
        fv = np.where(filled, 2.0 * self.s2_ei, 0.0)
        w = (food_days >= self.start) & (food_days < self.end)
        ei[w], fv[w] = self.ei_win, self.fill_var_win
        brk = np.zeros(len(food_days), bool)
        if self.brk_win is not None:
            brk[w] = self.brk_win
        # потребление вчера: нужен день lo − 1
        prev = pd.date_range(lo - pd.Timedelta(days=1), hi - pd.Timedelta(days=1), freq="D")
        ei_prev, _, _ = fill_neighbors(self.kcal, prev, last_known)
        ei_prev[np.isnan(ei_prev)] = self.ei_ref
        wp = (prev >= self.start) & (prev < self.end)
        ei_prev[wp] = self.ei_win
        u = (ei_prev - self.ei_ref) / 100.0
        # углеводы: история до сетки для сглаживания
        if self.carbs is not None:
            hist = pd.date_range(min(lo, self.start) - pd.Timedelta(days=CARB_HISTORY), hi - pd.Timedelta(days=1))
            c, _, _ = fill_neighbors(self.carbs, hist, last_known)
            c = pd.Series(c, index=hist).bfill().ffill().to_numpy()
            cbar = pd.Series(_smooth_carbs(c, tau)[1:], index=hist + pd.Timedelta(days=1))   # утро следующего дня
            win_m = pd.date_range(self.start, self.end)
            c_ref = float(cbar.reindex(win_m).mean())
            x = (cbar.reindex(days).to_numpy() - c_ref) / 100.0
            x[np.isnan(x)] = 0.0
        else:
            x = np.zeros(T)
        y = self.weight.reindex(days).to_numpy(float)
        dow = days.dayofweek.to_numpy()
        obs = self.weight.dropna()
        return _Inputs(days, y, ei, fv, w & ~brk, brk, x, u, dow, DOW_PRIOR_PCT[dow] * self.mean_weight / 100.0,
                       float(obs.iloc[0]), float(self.ei_ref))


def _unpack(theta: np.ndarray, opts: C2Options) -> dict:
    h, i = {}, 0
    h["sigma_e"] = float(np.exp(theta[i])); i += 1
    if opts.ar1:
        h["sigma_ar"] = float(np.exp(theta[i]))
        h["phi"] = float(0.98 / (1 + np.exp(-theta[i + 1])))
        i += 2
    h["q"] = float(np.exp(theta[i])) if opts.q_fixed is None else float(opts.q_fixed)
    return h


def _pack(h: dict, opts: C2Options) -> np.ndarray:
    th = [np.log(h["sigma_e"])]
    if opts.ar1:
        p = h["phi"] / 0.98
        th += [np.log(h["sigma_ar"]), np.log(p / (1 - p))]
    if opts.q_fixed is None:
        th.append(np.log(h["q"]))
    return np.array(th)


def _neg_log_prior(h: dict, opts: C2Options) -> float:
    def ln(v, prior):
        return 0.5 * ((np.log(v) - np.log(prior[0])) / prior[1]) ** 2
    s = ln(h["sigma_e"], SIGMA_E_PRIOR if opts.ar1 else SIGMA_E_ALONE)
    if opts.ar1:
        p = h["phi"] / 0.98
        s += ln(h["sigma_ar"], SIGMA_AR_PRIOR) + 0.5 * ((np.log(p / (1 - p)) - PHI_PRIOR[0]) / PHI_PRIOR[1]) ** 2
    if opts.q_fixed is None:
        s += ln(h["q"], Q_PRIOR)
    return float(s)


def _kalman(inp: _Inputs, h: dict, rho: float, opts: C2Options, lay: _Layout, smooth: bool = False) -> dict:
    """Фильтр (и при smooth — сглаживание Рауха–Тунга–Штрибеля). Возвращает логправдоподобие, конечное состояние,
    инновации и (при smooth) сглаженные средние и ковариации."""
    T, n = len(inp.days), lay.n
    eps = EPS_MASS if opts.mass else 0.0
    m = np.zeros(n)
    P = np.zeros((n, n))
    m[lay.M], P[lay.M, lay.M] = inp.m0, M_PRIOR_SD ** 2
    m[lay.E], P[lay.E, lay.E] = inp.e0, E_PRIOR_SD ** 2
    if lay.v is not None:
        P[lay.v, lay.v] = h["sigma_ar"] ** 2
    if lay.k is not None:
        m[lay.k], P[lay.k, lay.k] = CARB_K_PRIOR[0], CARB_K_PRIOR[1] ** 2
    if lay.g is not None:
        m[lay.g], P[lay.g, lay.g] = GUT_PRIOR[0], GUT_PRIOR[1] ** 2
    if lay.d is not None:
        P[lay.d:lay.d + 6, lay.d:lay.d + 6] = DOW_PRIOR_SD ** 2 * np.eye(6)
    r2 = h["sigma_e"] ** 2
    q2 = h["q"] ** 2
    phi = h.get("phi", 0.0)

    F = np.eye(n)
    F[lay.M, lay.E] = -1.0 / rho
    F[lay.E, lay.E] = 1.0 - eps / rho
    if lay.v is not None:
        F[lay.v, lay.v] = phi
    Q0 = np.zeros((n, n))
    Q0[lay.E, lay.E] = q2
    Q0[lay.A, lay.A] = 1e-6
    if lay.v is not None:
        Q0[lay.v, lay.v] = h["sigma_ar"] ** 2 * (1 - phi ** 2)

    ll = 0.0
    innov = np.full(T, np.nan)
    innov_var = np.full(T, np.nan)
    if smooth:
        mp, Pp, mf, Pf, Fs = (np.zeros((T, n)), np.zeros((T, n, n)), np.zeros((T, n)), np.zeros((T, n, n)),
                              np.zeros((T, n, n)))
    H = np.zeros((T, n))
    H[:, lay.M] = 1.0
    if lay.v is not None:
        H[:, lay.v] = 1.0
    if lay.k is not None:
        H[:, lay.k] = inp.x
    if lay.g is not None:
        H[:, lay.g] = inp.u
    if lay.d is not None:
        H[:, lay.d:lay.d + 6] = _Z[inp.dow]
    off = inp.d0 if lay.d is not None else np.zeros(T)

    for t in range(T):
        if smooth:
            mp[t], Pp[t] = m, P
        y = inp.y[t]
        if np.isfinite(y):
            hrow = H[t]
            Ph = P @ hrow
            S = float(hrow @ Ph) + r2
            nu = y - float(hrow @ m) - off[t]
            K = Ph / S
            m = m + K * nu
            P = P - np.outer(K, Ph)
            P = 0.5 * (P + P.T)
            ll -= 0.5 * (np.log(2 * np.pi * S) + nu * nu / S)
            innov[t], innov_var[t] = nu, S
        if smooth:
            mf[t], Pf[t] = m, P
        if t == T - 1:
            break
        Ft = F.copy()
        Ft[lay.A, lay.E] = 1.0 if inp.in_window[t] else 0.0
        c = np.zeros(n)
        c[lay.M] = inp.ei[t] / rho
        c[lay.E] = eps * inp.ei[t] / rho
        Q = Q0.copy()
        fv = inp.fill_var[t] / rho ** 2
        if inp.brk[t]:
            Q[lay.M, lay.M] += BREAK_VAR_KG2
        elif fv:
            Q[lay.M, lay.M] += fv
            Q[lay.M, lay.E] += eps * fv
            Q[lay.E, lay.M] += eps * fv
            Q[lay.E, lay.E] += eps * eps * fv
        if smooth:
            Fs[t] = Ft
        m = Ft @ m + c
        P = Ft @ P @ Ft.T + Q

    out = {"ll": ll, "m": m, "P": P, "innov": innov, "innov_var": innov_var, "H": H, "off": off}
    if smooth:
        ms, Ps = mf.copy(), Pf.copy()
        for t in range(T - 2, -1, -1):
            Ppn = Pp[t + 1] + 1e-9 * np.eye(n)
            J = np.linalg.solve(Ppn, (Pf[t] @ Fs[t].T).T).T
            ms[t] = mf[t] + J @ (ms[t + 1] - mp[t + 1])
            Ps[t] = Pf[t] + J @ (Ps[t + 1] - Ppn) @ J.T
        out.update(ms=ms, Ps=Ps)
    return out


def _bounds(opts: C2Options) -> np.ndarray:
    b = [(np.log(0.02), np.log(3.0))]
    if opts.ar1:
        b += [(np.log(0.02), np.log(3.0)), (-6.0, 6.0)]
    if opts.q_fixed is None:
        b.append((np.log(0.1), np.log(300.0)))
    return np.array(b)


def _fit_hyper(data: _Data, rho: float, opts: C2Options, lay: _Layout) -> dict:
    """MAP гиперпараметров (τ — по сетке) и приближение Лапласа: θ̂, ковариация, целевая функция."""
    best = None
    h0 = {"sigma_e": SIGMA_E_PRIOR[0] if opts.ar1 else SIGMA_E_ALONE[0], "sigma_ar": SIGMA_AR_PRIOR[0],
          "phi": 0.5, "q": Q_PRIOR[0]}
    bounds = _bounds(opts)
    for tau in (TAUS if opts.glycogen else (TAUS[0],)):
        inp = data.inputs(data.start, data.end, tau, data.end)

        def obj(th, inp=inp):
            h = _unpack(th, opts)
            return -_kalman(inp, h, rho, opts, lay)["ll"] + _neg_log_prior(h, opts)

        r = optimize.minimize(obj, _pack(h0, opts), method="L-BFGS-B", bounds=bounds)
        if best is None or r.fun < best["fun"]:
            best = {"hyper": {**_unpack(r.x, opts), "tau": tau}, "fun": float(r.fun), "theta": r.x, "obj": obj,
                    "inp": inp}
    # гессиан в θ̂ (центральные разности) → ковариация Лапласа
    th, f, k = best["theta"], best["obj"], len(best["theta"])
    step = 0.05
    Hm = np.zeros((k, k))
    for i in range(k):
        for j in range(i, k):
            ei, ej = np.eye(k)[i] * step, np.eye(k)[j] * step
            Hm[i, j] = Hm[j, i] = (f(th + ei + ej) - f(th + ei - ej) - f(th - ei + ej) + f(th - ei - ej)) / (4 * step ** 2)
    w, V = np.linalg.eigh(0.5 * (Hm + Hm.T))
    best["cov"] = (V / np.maximum(w, 1e-2)) @ V.T
    return best


def _hyper_draws(best: dict, opts: C2Options, n: int, seed: int) -> tuple[list[dict], np.ndarray]:
    """Розыгрыши гиперпараметров из приближения Лапласа с поправкой по важности (веса нормированы, обрезаны)."""
    rng = np.random.default_rng(seed)
    th, cov = best["theta"], best["cov"]
    L = np.linalg.cholesky(cov + 1e-12 * np.eye(len(th)))
    b = _bounds(opts)
    z = rng.standard_normal((n, len(th)))
    z[0] = 0.0                                             # первый — сам MAP
    draws = np.clip(th + z @ L.T, b[:, 0], b[:, 1])
    logw = np.array([-best["obj"](d) for d in draws]) + 0.5 * (z ** 2).sum(axis=1)
    w = np.exp(logw - logw.max())
    w = np.minimum(w, np.mean(w) * np.sqrt(n))            # обрезка тяжёлых весов (truncated IS)
    hyps = [{**_unpack(d, opts), "tau": best["hyper"]["tau"]} for d in draws]
    return hyps, w / w.sum()


@dataclass
class C2Fit:
    """Совместимость с проверками (validate.subset_check): данные заполнения питания окна."""
    days: pd.DatetimeIndex
    ei: np.ndarray
    food_missing: np.ndarray
    cov_e: np.ndarray


@dataclass
class C2Result:
    model: str
    start: pd.Timestamp
    end: pd.Timestamp
    window_days: int
    n_weight_missing: int
    n_food_filled: int
    reliable: bool
    mean_kcal: float
    weight_slope_kg_wk: float
    rho: float
    rho_sd: float
    fat_kg: float
    E: float                       # средний расход окна (дни start … end − 1), числа бота
    se_stat: float
    sd_rho: float
    sd_total: float
    ci90_low: float
    ci90_high: float
    E_now: float                   # расход в последний день
    E_now_sd: float                # статистика (ρ — та же доля, не включена)
    k: float = np.nan              # гликоген, кг на 100 г/д
    k_sd: float = np.nan
    g: float = np.nan              # еда вчера, кг на 100 ккал
    g_sd: float = np.nan
    weekday: str = ""              # d пн…вс, кг
    sigma_e: float = np.nan
    sigma_ar: float = np.nan
    phi: float = np.nan
    q: float = np.nan
    tau: float = np.nan
    loglik: float = np.nan         # логправдоподобие + лог априори гиперпараметров (MAP)
    noise_sd_kg: float = np.nan    # σ шума одного дня: √(σ_e² + σ_ar²)
    intake_sd: float = np.nan
    fat_estimates_used: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    hyper: dict = field(default_factory=dict, repr=False)
    fit: C2Fit | None = field(default=None, repr=False, compare=False)
    _data: _Data | None = field(default=None, repr=False, compare=False)
    _opts: C2Options | None = field(default=None, repr=False, compare=False)
    _innov: pd.Series | None = field(default=None, repr=False, compare=False)
    _carbs_full: pd.Series | None = field(default=None, repr=False, compare=False)   # для прогноза вне окна
    _hyps: list = field(default_factory=list, repr=False, compare=False)            # розыгрыши гиперпараметров
    _hw: np.ndarray | None = field(default=None, repr=False, compare=False)

    @property
    def noise_sd(self) -> float:
        return self.noise_sd_kg

    def residuals(self) -> pd.Series:
        """Нормированные инновации (ошибки прогноза на шаг) в кг: ν_t·σ̄/√F_t, σ̄ — медиана √F после разгона.
        Первые BURN_IN взвешиваний окна — NaN (диффузное начало). Дни без веса — NaN."""
        return self._innov.copy()

    def predict_weight(self, kcal: pd.Series, days) -> pd.DataFrame:
        """Вес по модели (тканевая часть + гликоген + еда вчера + день недели, без шума v и e) в любые дни:
        сглаживание по сетке, накрывающей окно и эти дни; вес наблюдается только в окне.

        Столбцы как у С0: pred, sd_line (статистика), sd_rho, noise_sd (σ одного дня, √(σ_e² + σ_ar²)), h, food_filled.
        """
        days = pd.DatetimeIndex(days)
        d = replace(self._data, kcal=kcal, carbs=self._carbs_full if self._data.carbs is not None else None)
        lo, hi = min(days.min(), self.start), max(days.max(), self.end)

        inp0 = d.inputs(lo, hi, self.hyper["tau"], hi)
        lay = _layout(self._opts)

        def run(rho, h=None):
            inp = inp0
            o = _kalman(inp, h or self.hyper, rho, self._opts, lay, smooth=True)
            Hs = o["H"].copy()
            if lay.v is not None:
                Hs[:, lay.v] = 0.0
            mean = np.einsum("ij,ij->i", Hs, o["ms"]) + o["off"]
            var = np.einsum("ij,ijk,ik->i", Hs, o["Ps"], Hs)
            idx = inp.days.get_indexer(days)
            return mean[idx], np.sqrt(np.maximum(var[idx], 0.0)), inp

        hyps, hw = self._hyps[:PREDICT_DRAWS], np.asarray(self._hw[:PREDICT_DRAWS])
        hw = hw / hw.sum()
        outs = [run(self.rho, h) for h in hyps]
        mu = np.array([o[0] for o in outs])
        var = np.array([o[1] ** 2 for o in outs])
        pred = hw @ mu
        sd = np.sqrt(hw @ (var + (mu - pred) ** 2))
        inp = outs[0][2]
        hstep = max(self.rho_sd, 1.0)
        dp = (run(self.rho + hstep)[0] - run(self.rho - hstep)[0]) / (2 * hstep)
        tw = np.flatnonzero(np.isfinite(inp.y))
        tau = np.asarray((days - self.start).days, float)
        tbar = float(np.mean((inp.days[tw] - self.start).days))
        # дни питания между окном и днём прогноза, заполненные соседями
        grid = pd.date_range(lo, hi, freq="D")
        filled = (~kcal.reindex(grid).notna().to_numpy()) & ((grid < self.start) | (grid >= self.end))
        cf = np.concatenate([[0], np.cumsum(filled)])
        i0 = grid.get_loc(self.start)
        idx = grid.get_indexer(days)
        nf = np.abs(cf[idx] - cf[i0])
        return pd.DataFrame({"pred": pred, "sd_line": sd, "sd_rho": np.abs(dp) * self.rho_sd,
                             "noise_sd": self.noise_sd_kg, "h": tau - tbar, "food_filled": nf}, index=days)

    def to_dict(self) -> dict:
        d = asdict(replace(self, fit=None, _data=None, _opts=None, _innov=None, _carbs_full=None, hyper={},
                             _hyps=[], _hw=None))
        for k in ("fit", "_data", "_opts", "_innov", "_carbs_full", "hyper", "_hyps", "_hw"):
            d.pop(k)
        d["fat_estimates_used"] = ", ".join(f"{e['date'].date()} ({e['fat_kg']:.1f} кг)"
                                            for e in d["fat_estimates_used"])
        d["notes"] = "; ".join(self.notes)
        return d


def _long_runs(mask: np.ndarray, max_len: int | None) -> np.ndarray:
    """Дни, входящие в серии True длиннее max_len подряд (None — никакие)."""
    out = np.zeros(len(mask), bool)
    if max_len is None:
        return out
    i = 0
    while i < len(mask):
        if mask[i]:
            j = i
            while j < len(mask) and mask[j]:
                j += 1
            if j - i > max_len:
                out[i:j] = True
            i = j
        else:
            i += 1
    return out


def _layout(opts: C2Options) -> _Layout:
    return _Layout(opts.ar1, opts.glycogen, opts.gut, opts.weekday)


def estimate_c2(daily: pd.DataFrame, estimates: list[FatEstimate], *, end=None, window_days: int = 28,
                options: C2Options = C2Options(), hyper: dict | None = None, n_rho_draws: int = 2000,
                seed: int = 0, hyper_draws: int = 40, max_fill_days: int | None = None, **_ignored) -> C2Result:
    """Оценка С2 за окно из `window_days` дней, заканчивающееся `end` (по умолчанию — последний день с весом).

    daily — дневной ряд: kcal, weight и (для гликогена) carbs_g. hyper — готовые гиперпараметры (без подбора
    и без интегрирования по ним). hyper_draws — розыгрышей гиперпараметров (Лаплас + важность); 1 — только MAP.
    max_fill_days — пропуски питания длиннее стольких дней подряд — разрыв (см. описание модуля); None — все
    пропуски заполняются соседями.
    Данные после `end` не используются.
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
    opts = options
    has_carbs = "carbs_g" in daily.columns and daily.loc[:end, "carbs_g"].notna().any()
    if opts.glycogen and not has_carbs:
        opts = replace(opts, glycogen=False)
        notes.append("нет углеводов — гликоген выключен")

    weight = daily["weight"].reindex(days)
    t = np.flatnonzero(weight.notna().to_numpy())
    if len(t) < MIN_WEIGHT_DAYS:
        raise ValueError(f"в окне {start.date()}–{end.date()} меньше {MIN_WEIGHT_DAYS} дней с весом")
    kcal = daily["kcal"].loc[:end]
    ei, ff, nbs = fill_neighbors_detail(kcal, days[:-1], end)
    if np.isnan(ei).any():
        raise ValueError(f"нет ни одной записи питания до {end.date()}")
    s2_ei, k_ei = intake_var(kcal, start, end)
    fm = np.flatnonzero(ff)
    cov_e = fill_error_cov(nbs, s2_ei) if len(fm) else np.zeros((0, 0))
    fill_var = np.zeros(len(ei))
    fill_var[fm] = np.diag(cov_e)
    brk = _long_runs(ff, max_fill_days)
    fill_var[brk] = 0.0
    n_wm, n_ff, n_brk = window_days - len(t), int((ff & ~brk).sum()), int(brk.sum())
    if n_wm:
        notes.append(f"вес: {n_wm} дн. без веса — без наблюдения")
    if n_ff:
        notes.append(f"питание: {n_ff} дн. заполнено средним соседних записанных дней; ошибка заполнения — шум перехода")
    if n_brk:
        notes.append(f"питание: {n_brk} дн. в пропусках длиннее {max_fill_days} дн. — разрыв, в среднее E не входят")
    if brk.all():
        raise ValueError("в окне нет дней питания вне разрывов")

    y = weight.to_numpy(float)[t]
    rr = rho_for_window(estimates, start, end, float(y.mean()), n_draws=n_rho_draws, seed=seed)
    carbs = daily["carbs_g"].loc[:end] if opts.glycogen else None
    data = _Data(start, end, kcal, carbs, weight, ei, fill_var, s2_ei, float(ei[~brk].mean()), float(y.mean()),
                 brk)
    lay = _layout(opts)

    if hyper is None:
        best = _fit_hyper(data, rr.rho, opts, lay)
        hyper, loglik = best["hyper"], -best["fun"]
        hyps, hw = _hyper_draws(best, opts, hyper_draws, seed) if hyper_draws > 1 else ([hyper], np.ones(1))
    else:
        hyper = {**hyper}
        hyper.setdefault("tau", TAUS[0])
        loglik = np.nan
        hyps, hw = [hyper], np.ones(1)

    inp = data.inputs(start, end, hyper["tau"], end)

    def run(rho):
        return _kalman(inp, hyper, rho, opts, lay)

    o = run(rr.rho)
    nE = int(inp.in_window.sum())
    # смесь по розыгрышам гиперпараметров: среднее и полная дисперсия (средняя + разброс средних)
    runs = [o] + [_kalman(inp, h, rr.rho, opts, lay) for h in hyps[1:]]
    mA = np.array([r["m"][lay.A] for r in runs]) / nE
    vA = np.array([r["P"][lay.A, lay.A] for r in runs]) / nE ** 2
    mE = np.array([r["m"][lay.E] for r in runs])
    vE = np.array([r["P"][lay.E, lay.E] for r in runs])
    E = float(hw @ mA)
    se = float(np.sqrt(hw @ (vA + (mA - E) ** 2)))
    E_now = float(hw @ mE)
    E_now_sd = float(np.sqrt(hw @ (vE + (mE - E_now) ** 2)))
    hstep = max(rr.sd, 1.0)
    dE = (run(rr.rho + hstep)["m"][lay.A] - run(rr.rho - hstep)["m"][lay.A]) / nE / (2 * hstep)
    sd_rho = float(abs(dE) * rr.sd)
    sd_tot = float(np.hypot(se, sd_rho))

    # остатки: нормированные инновации после разгона
    nu, F = o["innov"], o["innov_var"]
    obs = np.flatnonzero(np.isfinite(nu))
    keep = obs[BURN_IN:] if len(obs) > BURN_IN + 2 else obs[len(obs) // 2:]
    sref = float(np.sqrt(np.median(F[keep]))) if len(keep) else np.nan
    res = np.full(len(days), np.nan)
    res[keep] = nu[keep] / np.sqrt(F[keep]) * sref
    innov = pd.Series(res, index=days, name="resid")

    m, P = o["m"], o["P"]
    kv = (float(m[lay.k]), float(np.sqrt(P[lay.k, lay.k]))) if lay.k is not None else (np.nan, np.nan)
    gv = (float(m[lay.g]), float(np.sqrt(P[lay.g, lay.g]))) if lay.g is not None else (np.nan, np.nan)
    wd = ""
    if lay.d is not None:
        dvals = DOW_PRIOR_PCT * data.mean_weight / 100.0 + _Z @ m[lay.d:lay.d + 6]
        wd = " ".join(f"{n} {v:+.2f}" for n, v in zip(["пн", "вт", "ср", "чт", "пт", "сб", "вс"], dvals))

    reliable = len(t) >= 5 and k_ei >= 5
    if not reliable:
        notes.append(f"мало данных (дней с весом {len(t)}, записей питания {k_ei})")
    if all(e.date < start for e in rr.used):
        notes.append(f"оценок жира в окне нет — взята последняя до окна ({rr.used[-1].date.date()})")
    notes.append("слой B (ошибка учёта) не включён: E — в числах бота")
    notes.append("неопределённость гиперпараметров (σ, φ, q, τ) в интервал не входит")

    tw = t.astype(float)
    slope = float(np.polyfit(tw, y, 1)[0]) if len(t) > 1 else np.nan
    return C2Result(
        model=opts.name, start=start, end=end, window_days=window_days, n_weight_missing=n_wm, n_food_filled=n_ff,
        reliable=bool(reliable), mean_kcal=float(ei[~brk].mean()), weight_slope_kg_wk=7 * slope, rho=rr.rho,
        rho_sd=rr.sd, fat_kg=rr.fat_kg, E=E, se_stat=se, sd_rho=sd_rho, sd_total=sd_tot,
        ci90_low=E - Z90 * sd_tot, ci90_high=E + Z90 * sd_tot,
        E_now=E_now, E_now_sd=E_now_sd,
        k=kv[0], k_sd=kv[1], g=gv[0], g_sd=gv[1], weekday=wd,
        sigma_e=hyper["sigma_e"], sigma_ar=hyper.get("sigma_ar", np.nan) if opts.ar1 else np.nan,
        phi=hyper.get("phi", np.nan) if opts.ar1 else np.nan, q=hyper["q"],
        tau=hyper["tau"] if opts.glycogen else np.nan, loglik=float(loglik),
        noise_sd_kg=float(np.hypot(hyper["sigma_e"], hyper.get("sigma_ar", 0.0) if opts.ar1 else 0.0)),
        intake_sd=float(np.sqrt(s2_ei)), fat_estimates_used=list(rr.used), notes=notes, hyper=hyper,
        _hyps=hyps, _hw=hw,
        fit=C2Fit(days, ei, fm, cov_e), _data=data, _opts=opts, _innov=innov,
        _carbs_full=daily["carbs_g"] if opts.glycogen else None)


VERSIONS: dict[str, C2Options] = {
    "С2-0 (AR1)": C2Options(gut=False, mass=False),
    "С2-1 (+кишечник)": C2Options(mass=False),
    "С2-2 (+гликоген)": C2Options(glycogen=True, gut=False, mass=False),
    "С2-3 (+день недели)": C2Options(gut=False, weekday=True, mass=False),
    "С2-4 (+масса)": C2Options(gut=False),
    "С2-5 (всё без дня недели)": C2Options(glycogen=True),
    "С2-6 (всё)": C2Options(glycogen=True, weekday=True),
    "С2-7 (без AR1, всё остальное)": C2Options(ar1=False, glycogen=True, weekday=True),
    "С2-8 (кишечник + масса)": C2Options(),
    "С2-9 (кишечник + день недели + масса)": C2Options(weekday=True),
}
