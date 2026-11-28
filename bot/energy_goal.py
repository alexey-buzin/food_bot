"""Цель по калориям из оценки среднесуточного расхода энергии (решение пользователя 2026-10-14).

Каждый день D (после итога дня D − 1) по данным до конца дня D − 1 включительно:
1. «Точка» — день, где есть и вес дня, и записи питания. Окно — последние `window_points` (42) точек;
   дни без веса или без питания в счёт не идут, окно по календарю может быть длиннее.
2. Точек меньше `min_points` (21) — оценка не делается; цель — из [goals.<user_id>], если задана.
3. Модель С2-8 (bot/energy/c2.py, фильтр Калмана) на календарном отрезке от первой точки окна до последнего веса:
   E — средний расход за окно, E_now — текущий (последний день). Пропуск питания до `max_fill_days` дней подряд
   заполняется соседними днями, длиннее — разрыв: эти дни не входят в среднее E, вес через них не связан
   балансом энергии. Пропуски веса — просто дни без наблюдения.
4. Цель по калориям на день D = `share` × E (по умолчанию 0,7–0,9 E). Граница — E_now: если за день съедено больше,
   итог дня это показывает.
Жир (для энергии килограмма потерь ρ) — по обхватам из «измерения тела.csv» в папке архива (исследование 03).
Модель откалибрована для мужчин; при sex = ж в [energy.<id>] оценка не делается (цель — из [goals.<id>]).

Расчёт — в отдельном потоке (секунда-две), данные из базы читаются и результат пишется в основном потоке.
Одна строка на аккаунт и день. Цель дня пересчитывается, если после её расчёта менялись еда или вес прошлых дней
(дописали вчерашний ужин после ручного /total, поправили вес) — но только когда итоги этих дней уже пересчитаны:
пока задача итога любого прошлого дня ждёт или выполняется, цель не считается.
"""
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot import paths
from bot.config import Config, EnergyAccount, EnergySettings
from bot.db import Database, now
from bot.diary import Diary
from bot.weight import Weights

log = logging.getLogger("energy_goal")

GIRTHS_CSV = "измерения тела.csv"
# Формулы жира по обхватам, уравнение Форбса и недельный рисунок питания в bot/energy — для мужчин
MALE_ONLY = "модель расхода пока только для мужчин — цель из [goals.*]"


@dataclass(frozen=True)
class EnergyGoal:
    """Действующая цель дня (строка energy_goals со status = ok)."""
    local_date: str            # день, на который цель рассчитана
    kcal: "tuple[float, float]"
    e_mean: float
    e_low: float
    e_high: float
    e_now: float
    share: "tuple[float, float]"


def compute(food: dict, weights: dict, girths_csv: Optional[Path], account: EnergyAccount,
            settings: EnergySettings, day: str) -> dict:
    """Оценка для дня `day` по данным до day − 1 включительно. food, weights — дата → ккал / кг.

    Возвращает поля строки energy_goals (status, points, …, details). Чистая функция: без базы и Telegram.
    """
    if account.sex != "м":
        return {"status": "error", "points": 0,
                "details": {"error": MALE_ONLY}}
    import numpy as np
    import pandas as pd

    from bot.energy.c2 import C2Options, estimate_c2
    from bot.energy.composition import from_girths

    last = pd.Timestamp(day) - pd.Timedelta(days=1)
    kcal = pd.Series([float(v) for v in food.values()], index=pd.DatetimeIndex(list(food)), dtype=float)
    kg = pd.Series([float(v) for v in weights.values()], index=pd.DatetimeIndex(list(weights)), dtype=float)
    kcal, kg = kcal[kcal.index <= last].sort_index(), kg[kg.index <= last].sort_index()
    both = kcal.index.intersection(kg.index)
    out = {"status": "insufficient", "points": int(len(both)), "details": {}}
    if len(both) < settings.min_points:
        out["details"] = {"need": settings.min_points}
        return out
    start = both[-settings.window_points] if len(both) >= settings.window_points else both[0]
    end = kg.index[-1]
    days = pd.date_range(min(kcal.index[0], kg.index[0]), last, freq="D")
    daily = pd.DataFrame({"kcal": kcal.reindex(days), "weight": kg.reindex(days)})
    out["points"] = int(min(len(both), settings.window_points))
    out["window_start"], out["window_end"] = start.date().isoformat(), end.date().isoformat()
    try:
        if girths_csv is None or not girths_csv.exists():
            raise ValueError(f"нет файла «{GIRTHS_CSV}» — жир по обхватам не оценить")
        estimates, notes = from_girths(girths_csv, account.height_cm, birth_date=account.birth_date,
                                       weight=daily["weight"])
        if not estimates:
            raise ValueError("в «измерения тела» нет сессии обхватов с весом")
        r = estimate_c2(daily, estimates, end=end, window_days=(end - start).days + 1, options=C2Options(),
                        max_fill_days=settings.max_fill_days)
    except (ValueError, np.linalg.LinAlgError) as exc:
        out["status"] = "error"
        out["details"] = {"error": str(exc)}
        return out
    lo, hi = settings.share
    out.update(status="ok", e_mean=r.E, e_low=r.ci90_low, e_high=r.ci90_high, e_now=r.E_now, e_now_sd=r.E_now_sd,
               kcal_low=lo * r.E, kcal_high=hi * r.E)
    out["details"] = {"model": r.model, "share": [lo, hi], "calendar_days": r.window_days,
                      "weight_missing": r.n_weight_missing, "food_filled": r.n_food_filled,
                      "mean_kcal": r.mean_kcal, "weight_slope_kg_wk": r.weight_slope_kg_wk,
                      "rho": r.rho, "fat_kg": r.fat_kg, "se_stat": r.se_stat, "sd_rho": r.sd_rho,
                      "notes": list(r.notes) + list(notes)}
    return out


def goal_day(config: Config, moment: Optional[int] = None) -> str:
    """День, для которого сейчас ставится цель: тот же «сегодня», что у автоматического итога
    (до auto_total_hour им ещё считается только что закончившийся день)."""
    from bot.days import diary_date
    moment = now() if moment is None else moment
    delay = (config.auto_total_hour - config.day_start_hour) * 3600
    return diary_date(moment - delay, config.timezone, config.day_start_hour)


def ready(db: Database, owner: int, day: str) -> bool:
    """Цель на day ставится после итогов прошлых дней: ждём, пока задачи этих итогов не выполнятся.
    Итог, уже посчитанный вручную (и без изменений после него), ждать не нужно: задачи нет."""
    return not db.total_jobs_unfinished_before(owner, day)


def needs_update(db: Database, owner: int, day: str) -> bool:
    """Цели на day ещё нет, или после её расчёта менялись еда или вес прошлых дней."""
    row = db.conn.execute("SELECT created_at FROM energy_goals WHERE owner_id = ? AND local_date = ?",
                          (owner, day)).fetchone()
    if row is None:
        return True
    changed = db.data_changed_before(owner, day)
    return changed is not None and changed >= row["created_at"]


def load_inputs(db: Database, owner: int) -> "tuple[dict, dict]":
    food = {d.local_date: d.totals.kcal for d in Diary(db).totals_by_day(owner)}
    return food, Weights(db).day_weights(owner)


def save(db: Database, owner: int, day: str, row: dict, loaded_at: Optional[int] = None) -> None:
    """Записывает (или заменяет) цель дня. created_at — момент чтения данных: правка после него — повод пересчитать."""
    cols = ("status", "points", "window_start", "window_end", "e_mean", "e_low", "e_high", "e_now", "e_now_sd",
            "kcal_low", "kcal_high", "details", "created_at")
    values = [row.get(c) for c in cols[:-2]] + [json.dumps(row.get("details", {}), ensure_ascii=False),
                                                 now() if loaded_at is None else loaded_at]
    db.conn.execute(
        f"INSERT INTO energy_goals (owner_id, local_date, {', '.join(cols)}) VALUES ({', '.join('?' * (len(cols) + 2))})"
        f" ON CONFLICT (owner_id, local_date) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols)}",
        (owner, day, *values))


async def update_goals(db: Database, config: Config, moment: Optional[int] = None,
                       archive_base: "Path | None" = None) -> int:
    """Ставит (или пересчитывает) цель на сегодня, когда итоги прошлых дней посчитаны. Возвращает число оценок."""
    import asyncio
    day = goal_day(config, moment)
    done = 0
    for owner, account in config.energy_accounts.items():
        if not needs_update(db, owner, day) or not ready(db, owner, day):
            continue
        loaded_at = now()
        food, weights = load_inputs(db, owner)
        folder = config.accounts.get(owner)
        girths = paths.archive_path(folder, GIRTHS_CSV, base=archive_base) if folder else None
        try:
            row = await asyncio.to_thread(compute, food, weights, girths, account, config.energy, day)
        except Exception as exc:   # ошибка модели не должна останавливать итоги дня
            log.exception("оценка расхода на %s не удалась", day)
            row = {"status": "error", "points": 0, "details": {"error": type(exc).__name__}}
        save(db, owner, day, row, loaded_at)
        done += 1
        if row["status"] == "ok":
            log.info("цель на %s: %.0f–%.0f ккал (E %.0f, сейчас %.0f; точек %d)", day, row["kcal_low"],
                     row["kcal_high"], row["e_mean"], row["e_now"], row["points"])
        else:
            log.info("цель на %s не рассчитана: %s, точек %d %s", day, row["status"], row["points"],
                     row.get("details"))
    return done


def goal_for(db: Database, owner: int, day: str) -> Optional[EnergyGoal]:
    """Действующая на day цель: последняя рассчитанная не позже day. Если последняя — «мало данных» или ошибка,
    цели по расходу нет (итог дня берёт цель из config.ini)."""
    row = db.conn.execute(
        "SELECT * FROM energy_goals WHERE owner_id = ? AND local_date <= ? ORDER BY local_date DESC LIMIT 1",
        (owner, day)).fetchone()
    if row is None or row["status"] != "ok":
        return None
    share = json.loads(row["details"] or "{}").get("share", [0.7, 0.9])
    return EnergyGoal(row["local_date"], (row["kcal_low"], row["kcal_high"]), row["e_mean"], row["e_low"],
                      row["e_high"], row["e_now"], (share[0], share[1]))
