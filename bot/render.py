"""Ответы бота.

Ответ на сообщение о еде — Rich Message Telegram (Bot API 10.1+): абзацы и
НАСТОЯЩАЯ таблица с рамками и выравниванием столбцов. Все тексты — простые
строки (без HTML/Markdown), автоопределение ссылок в сообщении выключено, так
что ни одно название от модели не станет ссылкой или разметкой. Если приложение
Telegram не примет rich-сообщение, outbox отправит запасной вариант — тот же
ответ обычным текстом (`Reply.text`).

Формат — из инструкции пользователя, без пояснений расчёта и без даты/времени
(они видны у сообщения в Telegram). В ответе только ккал и белок: углеводы (и жиры)
считаются и хранятся — в базе и архиве, — но не показываются (решение пользователя 2026-09-23).
    [ккал] ккал, [белок] г белка
    ДИ: …
    <таблица по продуктам, сгруппированная по названию>
    ДИ за день: …
    Накоплено с начала дня: …
"""
import json
from dataclasses import dataclass
from typing import Optional

from bot.config import Goals
from bot.nutrition import Summary

HEADER = ["Продукт", "Ккал", "Белок, г", "Масса, г"]
ALIGN = ["left", "right", "right", "right"]


@dataclass(frozen=True)
class Reply:
    """rich — структура для sendRichMessage (только простые строки); text — запасной обычный текст."""
    rich: dict
    text: str


def _r(x: float) -> int:
    return int(round(x))


def _rows(summary: Summary) -> list:
    rows = []
    for g in summary.groups:
        mass = f"{'~' if g.mass_estimated else ''}{_r(g.grams)}"
        rows.append([g.name, str(_r(g.values["kcal"].point)), f"{g.values['protein'].point:.1f}", mass])
    return rows


def _plain_list(summary: Summary) -> list:
    return [f"• {name}, {mass} г — {kcal} ккал, Б {prot}"
            for name, kcal, prot, mass in _rows(summary)]


def ci_line(prefix: str, s: Summary) -> str:
    k0, k1 = s.ci("kcal")
    p0, p1 = s.ci("protein")
    return f"{prefix}: {_r(k0)} - {_r(k1)} ккал, {_r(p0)} - {_r(p1)} г белка"


def totals_line(s: Summary) -> str:
    t = s.totals
    return f"{_r(t['kcal'].point)} ккал, {_r(t['protein'].point)} г белка"


def _reply(before: list, table_of: Summary, after: list) -> Reply:
    """before/after — список пар (текст, жирный?)."""
    return _build(before, HEADER, ALIGN, _rows(table_of), _plain_list(table_of), after)


def _build(before: list, header: list, align: list, rows: list, plain_rows: list, after: list) -> Reply:
    rich = {
        "before": [{"text": t, "bold": b} for t, b in before],
        "table": {"header": header, "align": align, "rows": rows},
        "after": [{"text": t, "bold": b} for t, b in after],
    }
    text = "\n".join([t for t, _ in before] + plain_rows + [t for t, _ in after])
    return Reply(rich, text)


WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def day_label(day: str, message_day: str) -> str:
    """«📅 22.09.2026 (вчера)» — день дневника, в который идёт запись (если он не день сообщения)."""
    from datetime import date
    d, m = date.fromisoformat(day), date.fromisoformat(message_day)
    rel = {0: "сегодня", 1: "вчера", 2: "позавчера"}.get((m - d).days, WEEKDAYS[d.weekday()])
    return f"📅 {d.strftime('%d.%m.%Y')} ({rel})"


CONFIRM_HINT = "Подтвердите кнопкой (или ответьте «да» / «нет»)."
BUTTONS_YES_NO = (("Да", "y"), ("Нет", "n"))
# «Да» здесь — «это опечатка» (так же понимается текстовый ответ «да»).
BUTTONS_TYPO = (("Опечатка", "y"), ("Цифры верные", "n"))


def with_answer(text: str, label: str) -> str:
    """Текст вопроса после ответа (кнопки снимаются): дописан выбранный ответ."""
    return f"{text}\n\n→ {label}"


def product_title(p) -> str:
    """«Зерновой творог (рассыпчатый, Простоквашино 5%)» — полное название в скобках (иначе бренд)."""
    extra = p["full_name"] or p["brand"]
    return f"{p['name']} ({extra})" if extra else p["name"]


def variant_note(variants: list) -> str:
    """Пояснение в конце ответа: вариант продукта не уточнён и выбран по частоте. variants — строки products
    одного названия, самые частые первыми; показываем до трёх."""
    def label(p) -> str:
        return product_title(p) if (p["full_name"] or p["brand"]) else f"{p['name']} (без уточнений)"
    top = "; ".join(f"{i}) {label(p)} — {_times(p['uses'])}" for i, p in enumerate(variants[:3], 1))
    return (f"Не уточнено, какой именно «{variants[0]['name']}»: в памяти несколько вариантов, основной не "
            f"назначен. Взят самый частый. Чаще всего у вас были: {top}. "
            f"Другой вариант или основной — ответьте на это сообщение.")


def _times(n: int) -> str:
    word = "раз" if n % 10 in (0, 5, 6, 7, 8, 9) or 11 <= n % 100 <= 14 else "раза" if n % 10 in (2, 3, 4) else "раз"
    return f"{n} {word}"


def per100_line(v, given=None) -> str:
    """given — какие числа назвал человек; остальные помечаются «~» (оценка или найдено автоматически)."""
    kcal, prot, fat, carbs = v
    mark = (lambda n: "" if given is None or n in given else "~")  # noqa: E731
    return (f"{mark('kcal')}{_r(kcal)} ккал, Б {mark('protein')}{prot:.1f}, Ж {mark('fat')}{fat:.1f}, "
            f"У {mark('carbs')}{carbs:.1f} на 100 г")


def _given(row):
    from bot.memory import given_of  # здесь, чтобы не создавать цикл импортов
    return given_of(row)


def _num_short(v) -> str:
    return f"{float(v):.0f}" if float(v).is_integer() or float(v) >= 100 else f"{float(v):.1f}"


def tableware_line(entry: dict) -> str:
    if entry["value"] is None:
        return f"{entry['title']} — стандартный размер {_num_short(entry['standard'])} {entry['unit']}"
    return (f"{entry['title']} — {_num_short(entry['value'])} {entry['unit']} "
            f"(стандартный {_num_short(entry['standard'])} {entry['unit']})")


def default_line(d) -> str:
    return f"«{d['subject_name']}»: {d['question']} → {d['answer']}"


def confirm_default(change: dict, times: int) -> str:
    return "\n".join([f"Вы {_times(times)} ответили одинаково. Запомнить?", default_line(change),
                      "Тогда этот вопрос про этот продукт больше не будет задаваться, а ответ я буду учитывать сам.",
                      CONFIRM_HINT])


def confirm_memory(change: dict) -> str:
    if change["op"] == "forget_default":
        return "\n".join(["Забыть умолчание:", default_line(change["before"]), CONFIRM_HINT])
    if change["op"] == "tableware":
        return "\n".join(["Запомнить вашу посуду (для массы по фото):"]
                         + [f"• {tableware_line(e)}" for e in change["tableware"]] + [CONFIRM_HINT])
    title = product_title(change) + (" — основной" if change.get("set_default") else "")
    before = change.get("before")
    if change["op"] == "delete":
        lines = ["Удалить из памяти:", product_title(before), per100_line(change["per100"])]
    elif before is None:
        lines = ["Добавить в память:", title, per100_line(change["per100"])]
    else:
        lines = ["Изменить в памяти:", title]
        if product_title(before) != product_title(change):
            lines.append(f"было название: {product_title(before)}")
        lines += [f"было: {per100_line((before['per100_kcal'], before['per100_protein'], before['per100_fat'], before['per100_carbs']))}",
                  f"станет: {per100_line(change['per100'])}"]
    return "\n".join(lines + ["Прошлые записи не пересчитываются.", CONFIRM_HINT])


def confirm_recipe(change: dict) -> str:
    """Ваше блюдо по рецепту: состав на 100 г, из чего посчитан; для существующего — было / станет."""
    recipe, before = change["recipe"], change.get("before")
    parts = ", ".join(f"{i['name']} {i['grams']} г" for i in recipe["ingredients"])
    lines = ["Добавить в память ваше блюдо:" if before is None else "Обновить в памяти ваше блюдо:",
             product_title(change)]
    if before is None:
        lines.append(per100_line(change["per100"]))
    else:
        lines += [f"было: {per100_line(_p(before))}", f"станет: {per100_line(change['per100'])}"]
    lines += [f"Посчитано по рецепту: {parts} → готовое {recipe['cooked_grams']} г.",
              "Дальше пишите просто «" + change["name"].lower() + " 250 г». Прошлые записи не пересчитываются.",
              CONFIRM_HINT]
    return "\n".join(lines)


def label_typo(change: dict) -> str:
    """Шаг 1 при расхождении с памятью: не опечатка ли? (шаг 2 — confirm_memory)."""
    b = change["before"]
    return "\n".join([f"В памяти у «{product_title(b)}»: {per100_line(_p(b), _given(b))}",
                      f"Вы написали: {per100_line(change['per100'])}",
                      "Записано как вы написали. Это опечатка?",
                      "Ответьте кнопкой (или «да» — опечатка, «нет» — цифры верные)."])


def memory_done(change: dict) -> str:
    undo = "\nОтменить — /undo реплаем на это сообщение (7 дней)."
    if change["op"] == "default":
        return "Запомнено: " + default_line(change) + undo
    if change["op"] == "forget_default":
        return "Умолчание забыто: " + default_line(change["before"]) + undo
    if change["op"] == "tableware":
        return "Посуда запомнена:\n" + "\n".join(f"• {tableware_line(e)}" for e in change["tableware"]) + undo
    what = {"add": "Добавлено в память", "update": "Память обновлена", "delete": "Удалено из памяти"}[change["op"]]
    tail = "" if change["op"] == "delete" else f"\n{per100_line(change['per100'])}"
    default = " — основной" if change.get("set_default") else ""
    return f"{what}: {product_title(change)}{default}{tail}\nОтменить — /undo реплаем на это сообщение (7 дней)."


def confirm_memory_undo(when: str, current: list, before: list) -> str:
    """current/before — строки продуктов (dict) сейчас и после отката."""
    lines = [f"Откатить изменение памяти от {when}?"]
    before_ids = {r["id"] for r in before}
    for r in current:
        if r["id"] not in before_ids:
            lines.append(f"• удалить: {product_title(r)}")
    cur = {r["id"]: r for r in current}
    for r in before:
        mark = " — основной" if r["is_default"] else ""
        if r["id"] not in cur:
            lines.append(f"• вернуть: {product_title(r)}{mark} — {per100_line(_p(r))}")
        else:
            lines.append(f"• {product_title(cur[r['id']])}: {per100_line(_p(cur[r['id']]))}"
                         f" → {product_title(r)}{mark}: {per100_line(_p(r))}")
    return "\n".join(lines + [CONFIRM_HINT])


def confirm_personal_undo(when: str, kind: str, current: list, before: list, titles: dict) -> str:
    """Откат изменения умолчаний или посуды. titles — ref_id посуды → (название, единица)."""
    lines = [f"Откатить изменение от {when}?"]
    before_ids = {r["id"] for r in before}
    if kind in ("default", "forget_default"):
        lines += [f"• забыть: {default_line(r)}" for r in current if r["id"] not in before_ids]
        lines += [f"• вернуть: {default_line(r)}" for r in before if r["status"] == "active"]
    else:
        def title(r):
            name, unit = titles.get(r["ref_id"], (r["ref_id"], ""))
            return name, unit
        for r in current:
            if r["id"] not in before_ids:
                name, _ = title(r)
                lines.append(f"• {name} — вернуть стандартный размер")
        for r in before:
            name, unit = title(r)
            lines.append(f"• {name} — вернуть {_num_short(r['value'])} {unit}")
    return "\n".join(lines + [CONFIRM_HINT])


def _p(r) -> tuple:
    return (r["per100_kcal"], r["per100_protein"], r["per100_fat"], r["per100_carbs"])


def confirm_other_day(label: str, action: str, rows: list, entry_time: Optional[str] = None,
                      days_back: int = 0, twice_after: int = 7) -> str:
    """Вопрос-подтверждение изменения прошлого дня. rows — (название, масса, ккал).
    days_back > twice_after — давняя запись: предупреждение, что понадобится второе подтверждение."""
    what = "Записать в этот день:" if action == "create" else f"Исправить запись от {entry_time} на:"
    lines = [label]
    if days_back > twice_after:
        lines.append(f"⚠️ Это {days_back} дн. назад — понадобится подтвердить два раза.")
    lines += [what] + [f"• {n}, {m} г — {k} ккал" for n, m, k in rows]
    lines += [CONFIRM_HINT + " Другой день — напишите какой."]
    return "\n".join(lines)


def confirm_move(from_label: str, to_label: str, rows: list, entry_time: Optional[str] = None,
                 days_back: int = 0, twice_after: int = 7) -> str:
    """Вопрос-подтверждение переноса записи в другой день. rows — (название, масса, ккал)."""
    lines = [f"Перенести запись от {entry_time}", f"из {from_label}", f"в {to_label}?"]
    if days_back > twice_after:
        lines.append(f"⚠️ Это {days_back} дн. назад — понадобится подтвердить два раза.")
    lines += [f"• {n}, {m} г — {k} ккал" for n, m, k in rows]
    lines += [CONFIRM_HINT + " Другой день — напишите какой."]
    return "\n".join(lines)


def confirm_old_day_again(label: str, action: str, rows: list, days_back: int,
                          entry_time: Optional[str] = None) -> str:
    """Второй вопрос для давнего дня (старше недели)."""
    what = "записать в этот день" if action == "create" else f"исправить запись от {entry_time}"
    lines = [label, f"⚠️ Это {days_back} дн. назад. Точно {what}?"]
    lines += [f"• {n}, {m} г — {k} ккал" for n, m, k in rows]
    lines += ["Подтвердите ещё раз кнопкой (или ответьте «да» / «нет»)."]
    return "\n".join(lines)


def food_reply(message: Summary, day: Summary, corrected: bool = False,
               repeat_of: Optional[str] = None, interpretation: Optional[str] = None,
               questions: tuple = (), day_title: Optional[str] = None, notes: tuple = (),
               ambiguities: tuple = (), mass_notes: tuple = (), tips: tuple = ()) -> Reply:
    """repeat_of — время записи, которую это сообщение, похоже, повторяет; interpretation — как понята
    отсылка/уточнение (одно предложение); questions — вопрос о возможной опечатке."""
    before = [(day_title, True)] if day_title else []   # запись в другой день — первой строкой дата
    if corrected:
        before.append(("Исправлено", True))
    if interpretation:
        before.append((interpretation, False))
    before += [(n, False) for n in notes]            # «В памяти уточнено: …»
    if repeat_of:
        before.append((f"⚠️ Похоже на повтор записи от {repeat_of}. Если это ошибка — "
                       f"ответьте на это сообщение командой /undo.", False))
    before += [(totals_line(message), True), (ci_line("ДИ", message), False)]
    # Сравнения с целью здесь нет — только в итоге дня (решение пользователя 2026-09-23).
    after = [(f"Масса по фото: {n}", False) for n in mass_notes[:5]]   # как измерена масса по фото
    after += [(ci_line("ДИ за день", day), False), ("Накоплено с начала дня: " + totals_line(day), True)]
    after += [(f"❓ {q} Если ошибка — ответьте на это сообщение.", False) for q in questions]
    after += [(f"❓ {t} Ответьте реплаем или проигнорируйте: запись останется по оценке.", False) for t in tips]
    after += [(a, False) for a in ambiguities]
    return _reply(before, message, after)


def today_reply(local_date: str, day: Summary) -> Optional[Reply]:
    """None — записей за день нет (тогда отвечаем простым текстом)."""
    if not day.groups:
        return None
    before = [(f"Сегодня ({local_date})", True), ("Накоплено: " + totals_line(day), True),
              (ci_line("ДИ за день", day), False)]
    return _reply(before, day, [])


def memory_reply(numbered: list, query: Optional[str] = None, defaults: list = (), tableware: list = ()) -> str:
    """numbered — (номер, строка продукта); варианты одного названия идут подряд, основной — первым.
    defaults — ваши умолчания; tableware — ваша посуда (строки для tableware_line)."""
    extra = []
    if defaults:
        extra += ["\nВаши умолчания:"] + [f"• {default_line(d)}" for d in defaults]
    if tableware:
        extra += ["\nВаша посуда (для массы по фото):"] + [f"• {tableware_line(t)}" for t in tableware]
    if defaults or tableware:
        extra.append("Забыть — напишите словами («забудь, что гречка готовая»), бот переспросит.")
    products = [(i, r) for i, r in numbered if not r["recipe"]]
    recipes = [(i, r) for i, r in numbered if r["recipe"]]
    if not numbered:
        head = (f"В памяти нет продуктов и блюд по запросу «{query}». Весь список — /memory." if query else
                "Память о продуктах пока пуста. Она пополняется сама: из этикеток и найденного в интернете.")
        return "\n".join([head] + extra)
    lines = []
    for i, r in products:
        src = "этикетка" if r["source"] == "label" else f"сайт {r['source_domain'] or ''}".strip()
        default = " — основной" if r["is_default"] else ""
        lines.append(f"{i}. {product_title(r)} — {per100_line(_p(r), _given(r))} — {src}{default}")
    if recipes:
        lines.append(("\n" if products else "") + "Ваши блюда (рецепты):")
        for i, r in recipes:
            lines.append(f"{i}. {product_title(r)} — {per100_line(_p(r))} — {recipe_note(r)}")
    if any(len(_given(r)) < 4 for _, r in products):
        lines.append("\n~ — оценка или найдено в интернете (вы это число не указывали).")
    lines.append("\nИзменить или удалить — напишите словами (можно реплаем на этот список), "
                 "бот переспросит. Найти: /memory название")
    return "\n".join(lines + extra)


def recipe_note(r) -> str:
    """«готовое 2100 г, 5 ингредиентов» — из JSON рецепта."""
    try:
        recipe = json.loads(r["recipe"])
        return f"готовое {recipe['cooked_grams']} г, ингредиентов: {len(recipe['ingredients'])}"
    except (ValueError, KeyError, TypeError):
        return "рецепт"


# --- итог дня ---------------------------------------------------------------

TOTAL_HEADER = ["Продукт", "Ккал", "ДИ ккал", "Белок, г", "ДИ белка", "Масса, г"]
TOTAL_ALIGN = ["left", "right", "right", "right", "right", "right"]


def _goal_status(value: float, rng: "tuple[float, float]", unit: str, what: str, note: str = "") -> str:
    lo, hi = rng
    if value < lo:
        status = f"не хватает {_r(lo - value)} {unit}"
    elif value > hi:
        status = f"превышена на {_r(value - hi)} {unit}"
    else:
        status = "в пределах"
    return f"Цель {what} {_r(lo)}–{_r(hi)} {unit}{note}: {status}"


def day_total_reply(local_date: str, after: Summary, before: Summary, goals: Optional[Goals],
                    questions: list, trigger: str, energy=None) -> "tuple[Reply, dict]":
    """Сообщение итога дня и отчёт для архива (dict — простые строки).

    energy — цель по оценке расхода (bot/energy_goal.EnergyGoal): заменяет цель по калориям из config.ini и даёт
    границу «текущий расход»; белок — по-прежнему из goals."""
    k = after.k
    rows = []
    for g in after.groups:
        k0, k1 = g.values["kcal"].ci(k)
        p0, p1 = g.values["protein"].ci(k)
        mass = f"{'~' if g.mass_estimated else ''}{_r(g.grams)}"
        rows.append([g.name, str(_r(g.values["kcal"].point)), f"{_r(k0)}–{_r(k1)}",
                     f"{g.values['protein'].point:.1f}", f"{_r(p0)}–{_r(p1)}", mass])
    plain = [f"• {n}, {m} г — {kc} ккал ({kci}), Б {p} ({pci})" for n, kc, kci, p, pci, m in rows]

    suffix = {"auto": " (автоматически)", "clarification": " — обновлено по уточнению"}.get(trigger, "")
    head = [(f"Итог дня {local_date}{suffix}", True), (totals_line(after), True), (ci_line("ДИ", after), False)]
    tail = []
    kcal = after.totals["kcal"].point
    if energy is not None:
        lo, hi = energy.share
        note = f" ({_r(100 * lo)}–{_r(100 * hi)} % среднего расхода {_r(energy.e_mean)} ккал)"
        tail.append((_goal_status(kcal, energy.kcal, "ккал", "по калориям", note), False))
    elif goals is not None:
        tail.append((_goal_status(kcal, goals.kcal, "ккал", "по калориям"), False))
    if goals is not None:
        tail.append((_goal_status(after.totals["protein"].point, goals.protein, "г", "по белку"), False))
    if energy is not None and kcal > energy.e_now:
        tail.append((f"⚠️ Больше текущего расхода ({_r(energy.e_now)} ккал) на {_r(kcal - energy.e_now)} ккал", True))
    if (abs(after.totals["kcal"].point - before.totals["kcal"].point) >= 1
            or abs(after.totals["protein"].point - before.totals["protein"].point) >= 0.5):
        tail.append(("До пересчёта: " + totals_line(before), False))
    if questions:
        tail.append(("Уточните, чтобы сузить ДИ — ответьте на это сообщение:", True))
        tail += [(f"{i}. {q}", False) for i, q in enumerate(questions, 1)]
    reply = _build(head, TOTAL_HEADER, TOTAL_ALIGN, rows, plain, tail)
    report = {"title": head[0][0], "lines": [t for t, _ in head[1:]] + [t for t, _ in tail],
              "header": TOTAL_HEADER, "rows": rows}
    return reply, report
