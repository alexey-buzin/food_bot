"""Оценка среднесуточного расхода энергии (E) — копия алгоритма из проекта
«оценка среднесуточного потребления энергии» (рядом с папкой бота).

Файлы c0.py, c2.py, composition.py, constants.py — без изменений из tdee2/; tdee/ — модули оценки жира по
обхватам из прежнего пакета tdee/ (girths, bodyfat, forbes, constants). Основная модель — С2-8 (АЛГОРИТМ_С_НУЛЯ.md
§3а.9). Менять — в проекте оценки, затем копировать сюда; совпадение проверяет тест проекта
tests/test_bot_copy.py. Как бот ставит по E цели — bot/energy_goal.py.
"""
import os as _os

# Матрицы маленькие: многопоточный BLAS только замедляет (как в проекте оценки).
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    _os.environ.setdefault(_v, "1")
