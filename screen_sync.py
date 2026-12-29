"""Синхронизация скриншотов экрана установки ТЧХ2200 (камера 1).

Портировано с JavaSync_New (ScreenShotSync.java + W2200ScreenAnalyzer.java,
ветка web9-w2200-cam2-files-transfer) на Python и адаптировано под ПО
«ТНХ 2200 v1.0.0» этой установки. Отличия от W2200:

* на этой установке ОДНА камера (Camera 1) — кнопки тулбара определяют
  состояние процесса: зелёный квадрат «Остановить запуск» доступен —
  процесс идёт («Работаем»); зелёный треугольник «Дополнительный
  запуск» доступен — процесс остановлен («Стоим»);
* температуры читаются из статус-бара внизу окна: слева направо
  «<Actual> °C  <Set> °C  <скорость> °C/мин» (шаблонный OCR, глифы
  собраны с реальных скриншотов станции);
* скриншоты сохраняются в ОТДЕЛЬНУЮ папку TCH2200 (по отношению к
  скриншотам W2200): имя файла TCH2200_<серийный>_<дата>_<время>.png
  (у W2200 — W2200_<серийный>_...png), папка настраивается параметром
  ScreenShotDirectory;
* отражение на сервере — ТАБЛИЦЫ W2200, как у JavaSync_New / Main
  (ветки fix/setup-m-type-web-deferred-start и fix/setup-table-oom-w2200-serial):
  строки статуса камеры пишутся в MySQL w2200_status (Program_ID, IP,
  Camera, Status, Set/Actual, SetTemp/ActualTemp, Alarm, DateTime,
  ServerTime — те же поля, что клиент W2200 отправляет на сервлет
  UploadScreenShot), метаданные каждого скриншота — в w2200_screens
  (FileName, Size, HasWarning/HasError), а последний текущий скрин —
  в НОВУЮ таблицу w2200_last_screen: название файла (FileName) и
  картинка (PNG, MEDIUMBLOB). Последний скрин в БД пишут ОБА типа
  синхронизации: клиент JavaSync — на сервер через сервлет, TCH2200 —
  напрямую в MySQL; Main читает скрины из таблицы (w2200Shot.jsp);
* контроль выхода на температуру: если |Set - Actual| > dt дольше
  deltaTime — WARNING, дольше ErrorTime — ERROR (почта app_warning /
  app_error, как SendError у JavaSync); повторы — не чаще раза в 30 мин.

Цикл (каждые ScreenShotIntervalMin минут, настройка программы):
  1. Снимок экрана (PIL.ImageGrab).
  2. Анализ: кнопки запуска (работает/стоит) + OCR температур.
  3. Аннотирование: рамки вокруг индикатора и полей + подпись
     «CAMERA 1: Работаем · Set=… · Actual=…».
  4. Сохранение PNG в папку TCH2200 (история, очистка старше
     ScreenShotRetentionDays дней).
  5. Запись статуса и последнего скриншота в MySQL (серверное отражение).
  6. Контроль температур (только для работающей камеры).

Скриншоты доступны в веб-интерфейсе (страница «Камера», /screen/shot.png),
статистика — в /api/status (ключ "screen").
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import threading
import time

import mysql.connector
from mysql.connector import Error as MySQLError

from config_loader import get_bool, get_int, get_local_ip, load_settings

logger = logging.getLogger(__name__)

#: на этой установке одна камера
CAMERA_NO = 1

#: папка скриншотов по умолчанию — отдельная от W2200 (см. docstring)
DEFAULT_SCREENSHOT_DIRNAME = "TCH2200"

#: Таблицы серверного отражения — те же, что у W2200 (JavaSync_New
#: отправляет на сервлет UploadScreenShot -> Main пишет в MySQL).
#: Раньше использовались tch2200_screen_status / tch2200_screen_shot —
#: с 2026-12-28 запись ведётся в таблицы W2200, как в JavaSync_New и Main
#: (ветки fix/setup-m-type-web-deferred-start / fix/setup-table-oom-w2200-serial).
TABLE_STATUS = "w2200_status"
#: журнал скриншотов (метаданные: имя файла, размер, тревоги)
TABLE_SCREENS = "w2200_screens"
#: НОВАЯ таблица последнего текущего скрина установки: название файла
#: (FileName) + картинка (ScreenShot, PNG в MEDIUMBLOB). Пишется ОБИМИ
#: типами синхронизации (JavaSync через сервлет на сервере, TCH2200 —
#: напрямую), читается Main'ом (w2200Shot.jsp — скрин из таблицы).
TABLE_LAST_SCREEN = "w2200_last_screen"

# ------------------------------------------------------------------
#  Шаблоны глифов статус-бара «ТНХ 2200» (шрифт полей ~5x9).
#  Собраны с реальных скриншотов станции (active/passive, см. tests).
#  Формат: символ -> список вариантов; каждый вариант — строки одинаковой
#  ширины, '#' — тёмный пиксель.
# ------------------------------------------------------------------
GLYPHS: dict[str, list[list[str]]] = {
    "-": [["###"]],
    ".": [["#", "#"]],
    "0": [[".###.", "#..#.", "#...#", "#...#", "#...#", "#...#",
           "#...#", "#..#.", ".##.."]],
    "1": [["..#", "###", "..#", "..#", "..#", "..#", "..#", "..#", "..#"]],
    "2": [["####.", "...#.", "...#.", "...#.", "..##.", ".##..",
           "#....", "#....", "#####"]],
    "3": [["###.", "...#", "...#", "...#", ".##.", "...#", "...#", "...#", "###."]],
    "4": [["....#.", "...##.", "...##.", "..#.#.", ".#..#.", ".#..#.",
           "######", "....#.", "....#."],
          ["...#.", "..##.", "..#.#.", ".#..#.", ".#..#.", "######",
           "....#.", "....#.", "....#."]],
    "5": [[".###.", "#....", "#....", "####.", "...#.", "...##",
           "...#.", "...#.", "###.."]],
    "6": [[".###.", "##...", "#....", "####.", "#..##", "#...#",
           "#...#", "#..#.", ".###."],
          [".##.", "##..", "#...", "####", "#..##", "#...#", "#..#.", ".##."]],
    "7": [["#####", "....#", "...#.", "...#.", "..#..", "..#..", ".#...", ".#..."]],
    "8": [[".###.", "#..#.", "#..#.", "#..#.", ".##..", "#..#.",
           "#...#", "#..##", ".###."]],
    "9": [[".###.", "#..#.", "#...#", "#...#", "#..##", ".####",
           "...#.", "...#.", "###.."],
          [".###.", "#..#.", "#...#", "#..#", ".###.", "...#", "...#", ".##.."]],
    ":": [["#", ".", ".", "#"]],
    "C": [["..###", ".#...", "#....", "#....", "#....", "#....",
           "#....", ".#...", "..###"]],
    "°": [["###", "#..", "###"]],
}

# ------------------------------------------------------------- параметры
#: период между циклами (минуты), настройка ScreenShotIntervalMin
DEFAULT_INTERVAL_MIN = 5
#: допуск |Set-Actual| (в десятых °C), настройка TCH2200TempDT
DEFAULT_DT_TENTH = 30  # 3.0 °C
#: время удержания вне допуска до WARNING (мин), TCH2200WarnTimeMin
DEFAULT_WARN_MIN = 10
#: время удержания вне допуска до ERROR (мин), TCH2200ErrorTimeMin
DEFAULT_ERR_MIN = 30
#: хранение файлов скриншотов (дней), ScreenShotRetentionDays; 0 = всегда
DEFAULT_RETENTION_DAYS = 7
#: повтор warning/error по одной камере — не чаще, чем раз в N минут
WARN_REPEAT_MIN = 30
ERR_REPEAT_MIN = 30
#: повтор отчёта «снимок не удался» — не чаще раза в час
CAPTURE_REPORT_REPEAT_MIN = 60

#: зелёный иконок кнопок тулбара (запуск/остановить)
GREEN_G_MIN, GREEN_DELTA = 100, 25
#: размер блоба иконки (px)
BLOB_MIN, BLOB_MAX = 6, 45
#: полосы поиска (доля высоты экрана): ряд кнопок запуска тулбара и
#: статус-бар (геометрия окна «ТНХ 2200», развёрнутого на весь экран)
TOOLBAR_Y0, TOOLBAR_Y1 = 0.07, 0.125
STATUS_Y0, STATUS_Y1 = 0.50, 0.985
#: полоса поиска иконок по X (кнопки запуска — в левом углу тулбара;
#: зелёные ячейки таблицы паллет правее — вне полосы)
TOOLBAR_X1 = 0.25
#: граница «иконка Запуск» / «иконка Остановить» (доля ширины)
START_ICON_X_MAX = 0.08


def _lum(r: int, g: int, b: int) -> int:
    """Яркость пикселя (как в Java-анализаторе W2200ScreenAnalyzer)."""
    return (r * 77 + g * 151 + b * 28) >> 8


def parse_temp(text: str | None) -> float | None:
    """«-40.00» -> -40.0; «Off»/мусор OCR -> None (по образцу parseTemp)."""
    if not text:
        return None
    num = []
    seen_digit = False
    for ch in text:
        if ch.isdigit() or ch in "-.":
            if ch.isdigit():
                seen_digit = True
            num.append(ch)
        elif seen_digit:
            break
    s = "".join(num).rstrip(".")
    if not seen_digit:
        return None
    try:
        return float(s)
    except ValueError:
        return None


class ChamberInfo:
    """Состояние камеры 1 по скриншоту экрана."""

    def __init__(self, camera: int = CAMERA_NO):
        self.camera = camera
        #: True — процесс идёт («Работаем»), False — стоит, None — не найдено
        self.running: bool | None = None
        self.set_text: str | None = None
        self.actual_text: str | None = None
        self.rate_text: str | None = None
        self.set_temp: float | None = None
        self.actual_temp: float | None = None
        #: рамки для аннотирования (x, y, w, h)
        self.ind_rect: tuple[int, int, int, int] | None = None
        self.set_rect: tuple[int, int, int, int] | None = None
        self.act_rect: tuple[int, int, int, int] | None = None

    @property
    def has_temps(self) -> bool:
        return self.set_temp is not None and self.actual_temp is not None

    def status_ru(self) -> str:
        if self.running is None:
            return "нет данных"
        return "Работаем" if self.running else "Стоим"

    def status_row(self) -> dict:
        """Строка статуса для сервера/веба — те же поля, что у W2200."""
        return {
            "Camera": str(self.camera),
            "Status": ("RUN" if self.running else "STOP") if self.running is not None else "NO DATA",
            "Set": self.set_text or "",
            "Actual": self.actual_text or "",
            "SetTemp": self.set_temp if self.set_temp is not None else "",
            "ActualTemp": self.actual_temp if self.actual_temp is not None else "",
            "Alarm": "OK",
            "DateTime": datetime.datetime.now().strftime("%d.%m.%y %H:%M:%S"),
        }


class ScreenResult:
    """Результат анализа экрана."""

    def __init__(self):
        self.width = 0
        self.height = 0
        self.chambers: list[ChamberInfo] = []
        #: аннотированный PNG (байты) — снимок сохраняется даже без камер
        self.annotated_png: bytes | None = None
        #: пустой снимок (ошибка захвата) — расшифровка для журнала
        self.problem = ""


class TCH2200ScreenAnalyzer:
    """Анализ скриншотов экрана установки ТЧХ2200 (камера 1).

    Вся геометрия собирается по реальным скриншотам станции (1920x1080,
    окно «ТНХ 2200» развёрнуто): тулбар с кнопками запуска и статус-бар
    с полями температур. Поиск ведётся в относительных полосах, поэтому
    работает и на других разрешениях.
    """

    # ------------------------------------------------------------- захват
    @staticmethod
    def capture_screen():
        """Полный снимок экрана (PIL.ImageGrab; None при неудаче)."""
        try:
            from PIL import ImageGrab
            return ImageGrab.grab()
        except Exception as e:  # noqa: BLE001
            logger.error(f"Снимок экрана не удался: {e}")
            return None

    # -------------------------------------------------------------- анализ
    @staticmethod
    def analyze(img) -> ScreenResult:
        res = ScreenResult()
        if img is None:
            res.problem = "снимок экрана не выполнен (ImageGrab недоступен/ошибка)"
            return res
        res.width, res.height = img.size
        px = img.load()
        chamber = ChamberInfo(CAMERA_NO)

        # 1) кнопки запуска -> работает/стоит
        running = TCH2200ScreenAnalyzer._find_run_state(px, res.width, res.height, chamber)
        chamber.running = running
        if running is None:
            logger.info("Окно «ТНХ 2200» на экране не найдено (ПО не запущено?)")

        # 2) температуры статус-бара (даже для стоящей камеры)
        TCH2200ScreenAnalyzer._read_status_temps(px, res.width, res.height, chamber)

        if running is not None or chamber.actual_text or chamber.set_text:
            res.chambers.append(chamber)
        return res

    # ------------------------------------------------------ тулбар (работа)
    @staticmethod
    def _green_blobs(px, w, h):
        """Зелёные почти-квадратные блобы в полосе тулбара [(x0,y0,x1,y1)]."""
        y0, y1 = int(h * TOOLBAR_Y0), int(h * TOOLBAR_Y1)
        x1 = int(w * TOOLBAR_X1)
        mask: dict[tuple[int, int], bool] = {}
        for y in range(y0, y1):
            for x in range(0, x1):
                r, g, b = px[x, y][:3]
                if g >= GREEN_G_MIN and g - r >= GREEN_DELTA and g - b >= GREEN_DELTA:
                    mask[(x, y)] = True
        blobs = []
        seen = set()
        for (x, y) in mask:
            if (x, y) in seen:
                continue
            stack = [(x, y)]
            seen.add((x, y))
            bx0, bx1, by0, by1 = x, x, y, y
            while stack:
                cx, cy = stack.pop()
                bx0 = min(bx0, cx); bx1 = max(bx1, cx)
                by0 = min(by0, cy); by1 = max(by1, cy)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        p = (cx + dx, cy + dy)
                        if p in mask and p not in seen:
                            seen.add(p)
                            stack.append(p)
            bw, bh = bx1 - bx0 + 1, by1 - by0 + 1
            if BLOB_MIN <= bw <= BLOB_MAX and BLOB_MIN <= bh <= BLOB_MAX \
               and bw * 2 >= bh and bh * 2 >= bw \
               and bw * bh >= BLOB_MIN * BLOB_MIN:
                blobs.append((bx0, by0, bx1, by1))
        return blobs

    @staticmethod
    def _find_run_state(px, w, h, chamber):
        """Состояние по зелёной иконке тулбара.

        Кнопки «Дополнительный запуск» (▶) и «Остановить запуск» (■)
        подсвечиваются зелёным, когда доступны: зелёный квадрат —
        процесс ИДЁТ, зелёный треугольник — СТОИТ. Кнопка запуска —
        левая на тулбаре (иконка в первых 8% ширины), кнопка остановки —
        правее (10..45% ширины).
        """
        blobs = TCH2200ScreenAnalyzer._green_blobs(px, w, h)
        if not blobs:
            return None
        left = min(blobs, key=lambda b: b[0])
        chamber.ind_rect = (left[0] - 3, left[1] - 3,
                            left[2] - left[0] + 7, left[3] - left[1] + 7)
        if left[0] <= w * START_ICON_X_MAX:
            return False   # доступен «Запуск» — процесс остановлен
        return True        # доступен «Остановить» — процесс идёт

    # -------------------------------------------------- статусы температур
    @staticmethod
    def _text_rows(px, w, h):
        """Текстовые строки (тёмный текст на светлом фоне) в нижней полосе.

        Возвращает [(y0, y1)] сверху вниз; фон каждой строки светлый —
        тёмная панель задач Windows отсеивается.
        """
        y0, y1 = int(h * STATUS_Y0), int(h * STATUS_Y1)
        x0 = int(w * 0.5)
        rows = []
        in_line = False
        start = 0
        for y in range(y0, min(y1, h)):
            dark = light = 0
            n = 0
            for x in range(x0, w, 3):
                n += 1
                r, g, b = px[x, y][:3]
                l = _lum(r, g, b)
                if l < 150:
                    dark += 1
                elif l >= 200:
                    light += 1
            is_text = dark >= 3 and light > n * 0.5
            if is_text and not in_line:
                in_line, start = True, y
            elif not is_text and in_line:
                in_line = False
                if y - start >= 6:
                    rows.append((start, y - 1))
        if in_line and min(y1, h) - start >= 6:
            rows.append((start, min(y1, h) - 1))
        return rows

    @staticmethod
    def _clusters(px, x0, x1, y0, y1, thr=150):
        """Кластеры тёмных колонок [(x0, x1, ymin, ymax)] в полосе строки."""
        out = []
        in_c = False
        st = 0
        x = x0
        while x <= x1:
            ys = [y for y in range(y0, y1 + 1) if _lum(*px[x, y][:3]) < thr]
            if ys and not in_c:
                in_c, st = True, x
            elif not ys and in_c:
                in_c = False
                out.append((st, x - 1))
            x += 1
        if in_c:
            out.append((st, x1))
        res = []
        for (a, b) in out:
            ys = [y for y in range(y0, y1 + 1)
                  if any(_lum(*px[x, y][:3]) < thr for x in range(a, b + 1))]
            res.append((a, b, min(ys), max(ys)))
        return res

    @staticmethod
    def _deg_pair(a, b):
        """Пара кластеров «°C»: a=° (узкий, низкий), b=C (шире, выше)."""
        wa = a[1] - a[0] + 1
        ha = a[3] - a[2] + 1
        wb = b[1] - b[0] + 1
        hb = b[3] - b[2] + 1
        gap = b[0] - a[1] - 1
        return 2 <= wa <= 4 and 2 <= ha <= 5 and 4 <= wb <= 7 \
            and 6 <= hb <= 12 and 0 <= gap <= 3

    @staticmethod
    def _read_status_temps(px, w, h, chamber):
        """Читает поля Actual/Set статус-бара (шаблонный OCR).

        Поля статус-бара справа: «<Actual> °C» «<Set> °C» «<скорость>
        °C/мин». Первое числовое поле с «°C» — Actual, второе — Set.
        """
        x_half = int(w * 0.5)
        for (y0, y1) in reversed(TCH2200ScreenAnalyzer._text_rows(px, w, h)):
            cl = TCH2200ScreenAnalyzer._clusters(px, x_half, w - 1, y0, y1)
            if len(cl) < 5:
                continue
            # группировка в поля по промежутку >= 8 px
            fields = [[cl[0]]]
            for c in cl[1:]:
                if c[0] - fields[-1][-1][1] - 1 >= 8:
                    fields.append([c])
                else:
                    fields[-1].append(c)
            deg_fields = []
            for f in fields:
                if len(f) >= 4 and TCH2200ScreenAnalyzer._deg_pair(f[-2], f[-1]):
                    deg_fields.append(f)
            # нужны ДВА соседних поля с °C (Actual и Set); поле скорости
            # («°C/мин») парой не заканчивается и не попадает
            adj: list[list] = []
            for f in deg_fields:
                if adj and f[0][0] - adj[-1][-1][1] - 1 <= 40:
                    adj.append(f)
                else:
                    adj = [f]
                if len(adj) >= 2:
                    break
            if len(adj) < 2:
                continue
            actual_field, set_field = adj[0], adj[1]
            chamber.actual_text = TCH2200ScreenAnalyzer._recognize_number(
                px, actual_field[:-2], y0, y1)
            chamber.set_text = TCH2200ScreenAnalyzer._recognize_number(
                px, set_field[:-2], y0, y1)
            chamber.rate_text = None
            chamber.actual_temp = parse_temp(chamber.actual_text)
            chamber.set_temp = parse_temp(chamber.set_text)
            # рамки вокруг полей (для аннотирования)
            def rect(f):
                return (f[0][0] - 3, y0 - 2, f[-1][1] - f[0][0] + 7, y1 - y0 + 5)
            chamber.act_rect = rect(actual_field)
            chamber.set_rect = rect(set_field)
            return
        # строка с полями температур не найдена

    # ------------------------------------------------------------------ OCR
    @staticmethod
    def _glyph_bitmap(px, x0, x1, y0, y1, thr=150):
        """Битмап кластера: строки от первой до последней тёмной строки."""
        rows = []
        for y in range(y0, y1 + 1):
            row = "".join("#" if _lum(*px[x, y][:3]) < thr else "."
                          for x in range(x0, x1 + 1))
            if "#" in row:
                rows.append(row)
        if not rows:
            return None
        wcols = len(rows[0])
        cols = [any(r[i] == "#" for r in rows) for i in range(wcols)]
        if not any(cols):
            return None
        first = cols.index(True)
        last = len(cols) - 1 - cols[::-1].index(True)
        return [r[first:last + 1] for r in rows]

    @staticmethod
    def _match_glyph(bm):
        """Лучший символ таблицы GLYPHS для битмапа; '?' — нет совпадения."""
        best, best_score = "?", None
        gh, gw = len(bm), len(bm[0])
        for ch, variants in GLYPHS.items():
            for t in variants:
                th, tw = len(t), len(t[0])
                if abs(tw - gw) > 2 or abs(th - gh) > 2:
                    continue
                for dy in (-1, 0, 1):
                    score = 0
                    for y in range(max(gh, th)):
                        ra = bm[y] if y < gh else ""
                        ry = y + dy
                        rt = t[ry] if 0 <= ry < th else ""
                        for x in range(max(gw, tw)):
                            va = x < len(ra) and ra[x] == "#"
                            vb = x < len(rt) and rt[x] == "#"
                            if va != vb:
                                score += 1
                    if best_score is None or score < best_score:
                        best, best_score = ch, score
        if best_score is None or best_score > max(4, gw * gh // 3 + 3):
            return "?"
        return best

    @staticmethod
    def _recognize_number(px, clusters, y0, y1):
        """OCR кластеров числа (например '-','4','.','9','9' -> '-4.99')."""
        out = []
        for (cx0, cx1, _, _) in clusters:
            bm = TCH2200ScreenAnalyzer._glyph_bitmap(px, cx0, cx1, y0, y1)
            if bm is None:
                continue
            out.append(TCH2200ScreenAnalyzer._match_glyph(bm))
        return "".join(out) or None

    # --------------------------------------------------------- аннотирование
    @staticmethod
    def annotate(img, res: ScreenResult) -> bytes:
        """Рамки вокруг индикатора и полей + подпись статуса; PNG-байты.

        Подпись как у W2200: «CAMERA 1: Работаем · Set=… · Actual=…».
        """
        try:
            from PIL import ImageDraw, ImageFont
            out = img.copy()
            draw = ImageDraw.Draw(out)
            font = None
            for name, size in (("arialbd.ttf", 16), ("arial.ttf", 16),
                               ("DejaVuSans-Bold.ttf", 16), ("DejaVuSans.ttf", 15)):
                try:
                    font = ImageFont.truetype(name, size)
                    break
                except OSError:
                    continue
            if font is None:
                font = ImageFont.load_default()

            for ch in res.chambers:
                color = (0, 170, 0) if ch.running else (204, 0, 0)
                if ch.ind_rect:
                    x, y, w, h = ch.ind_rect
                    for i in range(3):
                        draw.rectangle([x - i, y - i, x + w + i, y + h + i], outline=color)
                for rect, col in ((ch.act_rect, (0, 51, 204)), (ch.set_rect, (0, 120, 120))):
                    if rect:
                        x, y, w, h = rect
                        for i in range(2):
                            draw.rectangle([x - i, y - i, x + w + i, y + h + i], outline=col)
                # подпись — правее индикатора на тулбаре
                label = f"CAMERA {ch.camera}: {ch.status_ru()}"
                if ch.actual_text or ch.set_text:
                    label += (f"  Set={ch.set_text or '?'}"
                              f"  Actual={ch.actual_text or '?'}")
                lx = (ch.ind_rect[0] + ch.ind_rect[2] + 12) if ch.ind_rect else 20
                ly = ch.ind_rect[1] - 6 if ch.ind_rect else int(res.height * 0.1)
                try:
                    tw = draw.textlength(label, font=font)
                except AttributeError:  # старый Pillow без textlength
                    tw = len(label) * 9
                draw.rectangle([lx - 2, ly - 18, lx + tw + 6, ly + 6], fill=(0, 0, 0))
                draw.text((lx + 2, ly - 15), label, fill=(255, 255, 255), font=font)

            import io
            buf = io.BytesIO()
            out.save(buf, format="PNG")
            return buf.getvalue()
        except Exception as e:  # noqa: BLE001
            logger.error(f"Аннотирование скриншота не удалось: {e}")
            return b""


def build_status_tables(mysql_conn) -> None:
    """Создаёт таблицы серверного отражения — те же, что у W2200.

    Как в JavaSync_New / Main (таблицы W2200_status / W2200_sreens,
    миграция Main sql/2026-12-21_w2200_status_screens.sql):
    w2200_status — история статуса камеры (те же поля, что клиент W2200
    отправляет на сервлет UploadScreenShot); w2200_screens — журнал
    скриншотов (метаданные: имя файла, размер, тревоги); плюс НОВАЯ
    таблица w2200_last_screen — последний текущий скрин установки
    (название файла + PNG в MEDIUMBLOB), её пишут оба типа синхронизации.
    Если таблицы уже созданы сервером Main — CREATE IF NOT EXISTS пропустит.
    Прежние таблицы tch2200_screen_status / tch2200_screen_shot больше
    не создаются и не пишутся (старые данные остаются, таблицы можно
    удалить вручную после проверки новых таблиц).
    """
    cursor = mysql_conn.cursor()
    try:
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE_STATUS} (
                ID INTEGER(11) NOT NULL AUTO_INCREMENT,
                Program_ID VARCHAR(20) NULL,
                IP CHAR(30) NULL,
                Camera INTEGER(2) NULL,
                Status VARCHAR(10) NULL,
                `Set` VARCHAR(20) NULL,
                Actual VARCHAR(20) NULL,
                SetTemp DOUBLE NULL,
                ActualTemp DOUBLE NULL,
                Alarm VARCHAR(10) NULL,
                DateTime VARCHAR(19) NULL,
                ServerTime VARCHAR(19) NULL,
                PRIMARY KEY (ID)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_bulgarian_ci
        """)
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE_SCREENS} (
                ID INTEGER(11) NOT NULL AUTO_INCREMENT,
                Program_ID VARCHAR(20) NULL,
                IP CHAR(30) NULL,
                FileName VARCHAR(100) NULL,
                Size INTEGER(11) NULL,
                HasWarning VARCHAR(1) NULL,
                HasError VARCHAR(1) NULL,
                DateTime VARCHAR(19) NULL,
                ServerTime VARCHAR(19) NULL,
                PRIMARY KEY (ID)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_bulgarian_ci
        """)
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE_LAST_SCREEN} (
                Program_ID VARCHAR(20) NOT NULL,
                Serial VARCHAR(50) NULL,
                IP CHAR(30) NULL,
                FileName VARCHAR(100) NULL,
                Size INTEGER(11) NULL,
                ScreenShot MEDIUMBLOB NULL,
                DateTime VARCHAR(19) NULL,
                ServerTime VARCHAR(19) NULL,
                PRIMARY KEY (Program_ID)
            ) ENGINE=MyISAM DEFAULT CHARSET=cp1251 COLLATE=cp1251_bulgarian_ci
        """)
        mysql_conn.commit()
        logger.info(f"Таблицы {TABLE_STATUS} / {TABLE_SCREENS} / "
                    f"{TABLE_LAST_SCREEN} проверены/созданы (как у W2200)")
    except MySQLError as e:
        logger.error(f"Ошибка создания таблиц серверного отражения: {e}")
        raise
    finally:
        cursor.close()


class ScreenShotWorker(threading.Thread):
    """Фоновый поток снятия/анализа/отправки скриншотов ТЧХ2200.

    Работает в одном процессе с веб-интерфейсом (как SyncWorker):
    каждые ScreenShotIntervalMin минут делает цикл (см. docstring модуля).
    При недоступности MySQL продолжает снимать скриншоты и сохранять их
    локально (серверное отражение возобновится при восстановлении БД).
    """

    def __init__(self, config: dict, settings_file: str = "settings.cfg"):
        super().__init__(name="screen-shot-worker", daemon=True)
        self.config = config
        self.settings_file = settings_file
        self.enabled = get_bool(config, "screenshot_enabled", True)
        self.interval_min = DEFAULT_INTERVAL_MIN
        self.temp_dt = DEFAULT_DT_TENTH / 10.0
        self.warn_min = DEFAULT_WARN_MIN
        self.err_min = DEFAULT_ERR_MIN
        self.retention_days = DEFAULT_RETENTION_DAYS
        base = os.path.dirname(os.path.abspath(__file__))
        self.directory = os.path.join(base, "screenshots", DEFAULT_SCREENSHOT_DIRNAME)
        self.mysql_conn = None
        self.settings: dict = {}
        self.serial = str(config.get("serial", "") or "")
        self._machine_id = 0
        self._options_id = None
        self._type = 0

        self._stop_event = threading.Event()
        self._run_now = threading.Event()
        self._cycle_lock = threading.Lock()  # не даёт наложиться двум циклам
        self.status_lock = threading.RLock()
        self._scan_in_progress = False
        self._next_run_at = 0.0

        # --- данные последнего цикла для веб-страницы «Камера» ---
        self.started_at: str | None = None
        self.last_cycle: str | None = None            # dd.MM.yy HH:mm:ss
        self.last_cycle_dt: datetime.datetime | None = None
        self.last_chambers: list[dict] = []
        self.last_shot: bytes | None = None           # аннотированный PNG
        self.last_shot_time: str | None = None
        self.last_shot_kb = 0
        self.last_status_note = ""                    # результат записи статуса
        self.last_shot_note = ""                      # результат записи скриншота
        self.last_error: str | None = None
        self.cycle_count = 0
        self._shot_loaded_from_db = False

        # --- состояние контроля температуры (камера 1) ---
        self._deviation_since: datetime.datetime | None = None
        self._last_warn_at = 0.0
        self._last_err_at = 0.0
        self._last_capture_report_at = 0.0

    # ------------------------------------------------------------- управление
    def trigger_now(self) -> bool:
        """Запросить немедленный цикл (кнопка в веб-UI)."""
        if not self.is_alive():
            return False
        self._run_now.set()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self._run_now.set()

    # ----------------------------------------------------------------- статус
    def status(self) -> dict:
        with self.status_lock:
            return {
                "alive": self.is_alive(),
                "running_now": self._scan_in_progress,
                "interval_min": self.interval_min,
                "directory": self.directory,
                "retention_days": self.retention_days,
                "last_cycle": self.last_cycle,
                "chambers": [dict(c) for c in self.last_chambers],
                "has_shot": self.last_shot is not None,
                "last_shot_time": self.last_shot_time,
                "last_shot_kb": self.last_shot_kb,
                "last_status_note": self.last_status_note,
                "last_shot_note": self.last_shot_note,
                "last_error": self.last_error,
                "cycle_count": self.cycle_count,
                "next_run_in": self._next_run_in(),
            }

    def _next_run_in(self):
        if not self.is_alive():
            return None
        if self._scan_in_progress:
            return 0
        if self._next_run_at <= 0:
            return None
        return max(0, int(self._next_run_at - time.time()))

    def get_last_shot(self) -> bytes | None:
        """Последний аннотированный PNG (для /screen/shot.png).

        После перезапуска веб-интерфейса берётся из MySQL
        (w2200_last_screen — как у обоих типов синхронизации) —
        скриншот остаётся доступен и при недоступности экрана станции.
        """
        with self.status_lock:
            if self.last_shot is not None:
                return self.last_shot
        if self._shot_loaded_from_db:
            return None
        self._shot_loaded_from_db = True
        try:
            if not self._ensure_mysql():
                return None
            cursor = self.mysql_conn.cursor()
            # сначала по Program_ID (как у W2200), затем по серийному —
            # на случай, когда program_options_id ещё не определён
            row = None
            pid = self._program_id()
            if pid:
                cursor.execute(
                    f"SELECT ScreenShot FROM {TABLE_LAST_SCREEN} "
                    "WHERE Program_ID = %s",
                    (pid,))
                row = cursor.fetchone()
            if (not row or not row[0]) and self.serial:
                cursor.execute(
                    f"SELECT ScreenShot FROM {TABLE_LAST_SCREEN} "
                    "WHERE Serial = %s",
                    (self.serial,))
                row = cursor.fetchone()
            cursor.close()
            if row and row[0]:
                with self.status_lock:
                    self.last_shot = bytes(row[0])
                    if not self.last_shot_time:
                        self.last_shot_time = self.last_cycle
                return self.last_shot
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Не удалось загрузить последний скриншот из MySQL: {e}")
        return None

    # ------------------------------------------------------------- настройки
    def _load_options(self) -> bool:
        """Настройки программы из БД (как у SyncWorker) с фолбэком к cfg.

        Возвращает True, если серверное отражение доступно (MySQL + serial).
        При недоступности БД цикл продолжает работать локально: снимки
        сохраняются в папку, страница «Камера» показывает последнее состояние.
        """
        from config_loader import read_or_create_settings
        cfg = self.config or read_or_create_settings(self.settings_file)
        local = {
            "ScreenShotIntervalMin": get_int(cfg, "screenshot_interval_min", 0),
            "TCH2200TempDT": get_int(cfg, "screenshot_temp_dt", 0),
            "TCH2200WarnTimeMin": get_int(cfg, "screenshot_warn_time_min", 0),
            "TCH2200ErrorTimeMin": get_int(cfg, "screenshot_error_time_min", 0),
            "ScreenShotRetentionDays": get_int(cfg, "screenshot_retention_days", 0),
        }
        try:
            interval = int(str(self.settings.get("ScreenShotIntervalMin", "")).strip())
        except (TypeError, ValueError):
            interval = 0
        if interval <= 0:
            interval = local["ScreenShotIntervalMin"]
        if interval > 0:
            self.interval_min = max(1, min(60, interval))

        for key, attr, default in (
                ("TCH2200TempDT", "temp_dt_tenth", DEFAULT_DT_TENTH),
                ("TCH2200WarnTimeMin", "warn_min", DEFAULT_WARN_MIN),
                ("TCH2200ErrorTimeMin", "err_min", DEFAULT_ERR_MIN),
                ("ScreenShotRetentionDays", "retention_days", DEFAULT_RETENTION_DAYS)):
            try:
                val = int(str(self.settings.get(key, "")).strip())
            except (TypeError, ValueError):
                val = 0
            if val <= 0:
                val = local.get(key, 0) or 0
            if val <= 0:
                val = default
            if key == "TCH2200TempDT":
                self.temp_dt = val / 10.0
            else:
                setattr(self, attr, val)
        self.retention_days = max(0, min(365, self.retention_days))
        self.err_min = max(1, self.err_min)
        self.warn_min = max(1, self.warn_min)

        # папка скриншотов: настройка БД ScreenShotDirectory -> локальное
        # зеркало (settings.cfg screenshot_directory) -> отдельная папка
        # TCH2200 рядом с программой (НЕ папка W2200)
        directory = str(self.settings.get("ScreenShotDirectory", "") or "").strip() \
            or str(cfg.get("screenshot_directory", "") or "").strip()
        if directory:
            self.directory = directory
        try:
            os.makedirs(self.directory, exist_ok=True)
        except OSError as e:
            logger.error(f"Не удалось создать папку скриншотов {self.directory}: {e}")
        return True

    def _setup(self) -> bool:
        """Подключение к MySQL и загрузка настроек программы.

        Ошибка не останавливает поток: циклы продолжаются в локальном
        режиме (настройки — из settings.cfg/умолчаний), а БД проверяется
        повторно на каждом цикле.
        """
        try:
            if not self._ensure_mysql():
                # локальный режим: настройки берём из settings.cfg
                self._load_options()
                return False
            settings = load_settings(self.mysql_conn, self.serial)
            self.settings = settings
            self._options_id = settings.get("_options_id")
            self._machine_id = settings.get("_machine_id") or 0
            self._type = settings.get("_type") or 0
            build_status_tables(self.mysql_conn)
            self._load_options()
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Настройки скриншотов из БД недоступны "
                           f"({e}); работает локальное зеркало настроек")
            self.settings = {}
            self._load_options()
            return False

    def _ensure_mysql(self) -> bool:
        """Живое соединение с MySQL (переподключение при необходимости)."""
        try:
            if self.mysql_conn is not None and self.mysql_conn.is_connected():
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            cfg = {k: self.config[k] for k in
                   ("host", "user", "password", "database", "charset")}
            port = get_int(self.config, "port", 0)
            if port:
                cfg["port"] = port
            self.mysql_conn = mysql.connector.connect(**cfg)
            logger.info("Соединение с MySQL (скриншоты) установлено.")
            return True
        except MySQLError as e:
            logger.warning(f"MySQL для скриншотов недоступен: {e}")
            self.mysql_conn = None
            return False

    # ------------------------------------------------------------------ цикл
    def _cycle(self) -> None:
        """Один цикл: снимок -> анализ -> аннотирование -> папка -> MySQL."""
        if not self._cycle_lock.acquire(blocking=False):
            logger.info("Цикл скриншотов пропущен: предыдущий ещё выполняется")
            return
        mail = None
        try:
            from mail_logger import get_mail_logger
            mail = get_mail_logger()
        except Exception:  # noqa: BLE001
            mail = None
        try:
            now = datetime.datetime.now()
            now_str = now.strftime("%d.%m.%y %H:%M:%S")

            # 1) снимок и анализ
            img = TCH2200ScreenAnalyzer.capture_screen()
            res = TCH2200ScreenAnalyzer.analyze(img)
            if res.width == 0:
                # снимок не удался: отчёт на сервер не чаще раза в час
                self._report_capture_problem(mail)
                with self.status_lock:
                    self.last_error = res.problem
                return
            # 2) аннотирование
            res.annotated_png = TCH2200ScreenAnalyzer.annotate(img, res)

            # 3) сохранение в отдельную папку TCH2200
            #    (имя — как у W2200: <УСТАНОВКА>_<серийный>_<дата>_<время>.png)
            file_name = ""
            if res.annotated_png:
                safe_serial = re.sub(r"[^0-9A-Za-z_-]", "", self.serial)
                file_name = (f"{DEFAULT_SCREENSHOT_DIRNAME}_"
                             f"{safe_serial + '_' if safe_serial else ''}"
                             f"{now.strftime('%Y%m%d_%H%M%S')}.png")
                try:
                    os.makedirs(self.directory, exist_ok=True)
                    path = os.path.join(self.directory, file_name)
                    with open(path, "wb") as f:
                        f.write(res.annotated_png)
                    logger.info(f"Скриншот TCH2200 сохранён: {path} "
                                f"({len(res.annotated_png) // 1024} КБ)")
                except OSError as e:
                    logger.error(f"Не удалось сохранить скриншот {file_name}: {e}")
                    file_name = ""

            # 4) контроль температур (камера 1, только работающая)
            alarm = "OK"
            for ch in res.chambers:
                alarm = self._check_temperature(ch, mail, now)

            # строка статуса камеры для сервера/веба
            row = None
            if res.chambers:
                row = res.chambers[0].status_row()
                row["Alarm"] = alarm
            elif not res.problem:
                # ПО не запущено — тоже полезное состояние («нет данных»)
                row = ChamberInfo(CAMERA_NO).status_row()

            # 5) серверное отражение (MySQL): статус + журнал скриншотов
            #    (w2200_screens) + последний текущий скрин (w2200_last_screen)
            status_note = shot_note = "локальный режим (MySQL недоступен)"
            if self._ensure_mysql():
                if row is not None:
                    if self._send_status_row(row, res, file_name, now):
                        status_note = (f"отправлено (камера {row['Camera']}: "
                                        f"{row['Status']}"
                                        + (f", Set={row['Set']}, Actual={row['Actual']}"
                                           if row['Set'] or row['Actual'] else "") + ")")
                    else:
                        status_note = "не удалось отправить"
                else:
                    status_note = "нет данных о камере"
                if res.annotated_png and file_name:
                    ok_last = self._send_shot(res.annotated_png, file_name, now)
                    ok_journal = self._send_screen_row(
                        res.annotated_png, file_name, now,
                        alarm == "WARNING", alarm == "ERROR")
                    if ok_last:
                        shot_note = (f"отправлен ({len(res.annotated_png) // 1024} КБ)")
                        if not ok_journal:
                            shot_note += " (журнал w2200_screens не записан)"
                    else:
                        shot_note = "не удалось отправить"

            # 6) публикация для страницы «Камера»
            with self.status_lock:
                self.last_cycle = now_str
                self.last_cycle_dt = now
                self.last_chambers = [row] if row else []
                if res.annotated_png:
                    self.last_shot = res.annotated_png
                    self.last_shot_time = now_str
                    self.last_shot_kb = len(res.annotated_png) // 1024
                self.last_status_note = status_note
                self.last_shot_note = shot_note
                self.last_error = None
                self.cycle_count += 1
            logger.info(
                f"Цикл скриншотов TCH2200: {status_note}; скриншот {shot_note}"
                + (f"; файл {file_name}" if file_name else ""))

            # 7) очистка старых скриншотов (файлы и строки MySQL)
            self._cleanup_retention()
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Цикл скриншотов аварийно завершён: {e}")
            with self.status_lock:
                self.last_error = str(e)
        finally:
            self._cycle_lock.release()

    def _report_capture_problem(self, mail) -> None:
        """Отчёт «снимок не удался» — в журнал каждый раз, на сервер раз в час."""
        logger.error("Снимок экрана TCH2200 не удался (см. причины выше)")
        if time.time() - self._last_capture_report_at >= CAPTURE_REPORT_REPEAT_MIN * 60:
            self._last_capture_report_at = time.time()
            if mail is not None:
                mail.error("Цикл скриншотов TCH2200: снимок экрана не удался",
                           "Проверьте, что веб-интерфейс запущен на станции "
                           "TCH2200 с активным рабочим столом (не как службу "
                           "без доступа к экрану).")

    # ------------------------------------------------ контроль температуры
    def _check_temperature(self, ch: ChamberInfo, mail, now: datetime.datetime) -> str:
        """Контроль |Set-Actual| > dt (как W2200 ScreenShotSync).

        Возвращает Alarm строки: OK / WARNING / ERROR. Повторы
        предупреждений — не чаще раза в WARN_REPEAT_MIN/ERR_REPEAT_MIN минут.
        """
        if not ch.running or not ch.has_temps:
            self._deviation_since = None
            return "OK"
        diff = abs(ch.set_temp - ch.actual_temp)
        if diff <= self.temp_dt:
            if self._deviation_since is not None:
                self._deviation_since = None
                logger.info(f"Камера {ch.camera}: температура вернулась в допуск "
                            f"(|Set-Actual| = {round(diff, 1)} °C)")
            return "OK"
        if self._deviation_since is None:
            self._deviation_since = now
        held_min = (now - self._deviation_since).total_seconds() / 60.0
        if held_min >= self.err_min:
            msg = (f"Ошибка выхода камеры {ch.camera} на температуру: "
                   f"|Set({ch.set_temp}) - Actual({ch.actual_temp})| = "
                   f"{round(diff, 1)} °C > {self.temp_dt} °C уже "
                   f"{int(held_min)} мин (порог {self.err_min} мин)")
            self._send_once(mail, True, msg)
            return "ERROR"
        if held_min >= self.warn_min:
            msg = (f"Внимание (warning): проблема с установкой температуры "
                   f"в камере {ch.camera}: |Set({ch.set_temp}) - "
                   f"Actual({ch.actual_temp})| = {round(diff, 1)} °C > "
                   f"{self.temp_dt} °C уже {int(held_min)} мин "
                   f"(порог {self.warn_min} мин)")
            self._send_once(mail, False, msg)
            return "WARNING"
        return "OK"

    def _send_once(self, mail, error: bool, msg: str) -> None:
        """Отправка warning/error с троттлингом (как sendOnce у W2200)."""
        last = self._last_err_at if error else self._last_warn_at
        repeat = (ERR_REPEAT_MIN if error else WARN_REPEAT_MIN) * 60
        if time.time() - last < repeat:
            return
        if error:
            self._last_err_at = time.time()
        else:
            self._last_warn_at = time.time()
        (logger.error if error else logger.warning)(msg)
        if mail is not None:
            (mail.error if error else mail.warning)(
                "Скриншоты TCH2200: проблема с температурой" if error
                else "Скриншоты TCH2200: предупреждение по температуре", msg)

    # ---------------------------------------------------- серверное отражение
    def _program_id(self) -> str:
        """Program_ID записи (как ID клиента JavaSync): ID из
        program_options_id; при его отсутствии — серийный номер."""
        pid = self._options_id or 0
        return str(pid) if pid else str(self.serial or "")

    def _send_status_row(self, row: dict, res: ScreenResult,
                         file_name: str, now: datetime.datetime) -> bool:
        """INSERT строки статуса в w2200_status (как UploadScreenShot)."""
        try:
            cursor = self.mysql_conn.cursor()
            cursor.execute(
                f"INSERT INTO {TABLE_STATUS} "
                "(`Program_ID`, `IP`, `Camera`, `Status`, `Set`, `Actual`, "
                "`SetTemp`, `ActualTemp`, `Alarm`, `DateTime`, `ServerTime`) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (self._program_id(), get_local_ip(),
                 int(row.get("Camera", CAMERA_NO)),
                 row.get("Status", "NO DATA"),
                 row.get("Set") or None, row.get("Actual") or None,
                 row.get("SetTemp") if row.get("SetTemp") != "" else None,
                 row.get("ActualTemp") if row.get("ActualTemp") != "" else None,
                 row.get("Alarm", "OK"),
                 now.strftime("%Y-%m-%d %H:%M:%S"),
                 now.strftime("%Y-%m-%d %H:%M:%S")))
            self.mysql_conn.commit()
            cursor.close()
            return True
        except MySQLError as e:
            logger.error(f"Не удалось записать статус камеры в MySQL: {e}")
            try:
                self.mysql_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return False

    def _send_screen_row(self, png: bytes, file_name: str,
                         now: datetime.datetime,
                         has_warning: bool = False,
                         has_error: bool = False) -> bool:
        """INSERT метаданных скриншота в w2200_screens (как storeScreen у Main)."""
        try:
            cursor = self.mysql_conn.cursor()
            cursor.execute(
                f"INSERT INTO {TABLE_SCREENS} "
                "(`Program_ID`, `IP`, `FileName`, `Size`, `HasWarning`, "
                "`HasError`, `DateTime`, `ServerTime`) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (self._program_id(), get_local_ip(), file_name,
                 len(png), "1" if has_warning else "0",
                 "1" if has_error else "0",
                 now.strftime("%Y-%m-%d %H:%M:%S"),
                 now.strftime("%Y-%m-%d %H:%M:%S")))
            self.mysql_conn.commit()
            cursor.close()
            return True
        except MySQLError as e:
            logger.error(f"Не удалось записать метаданные скриншота в MySQL: {e}")
            try:
                self.mysql_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return False

    def _send_shot(self, png: bytes, file_name: str,
                   now: datetime.datetime) -> bool:
        """Последний текущий скрин в w2200_last_screen (имя файла + PNG).

        Одна строка на установку (PRIMARY KEY Program_ID), перезапись
        ON DUPLICATE KEY UPDATE — в БД всегда последний текущий скрин;
        ту же таблицу пишет сервер Main для клиента JavaSync (сервлет
        UploadScreenShot) — таблица общая для обоих типов синхронизации.
        """
        try:
            cursor = self.mysql_conn.cursor()
            cursor.execute(
                f"INSERT INTO {TABLE_LAST_SCREEN} "
                "(`Program_ID`, `Serial`, `IP`, `FileName`, `Size`, "
                "`ScreenShot`, `DateTime`, `ServerTime`) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE `Serial`=VALUES(`Serial`), "
                "`IP`=VALUES(`IP`), `FileName`=VALUES(`FileName`), "
                "`Size`=VALUES(`Size`), `ScreenShot`=VALUES(`ScreenShot`), "
                "`DateTime`=VALUES(`DateTime`), `ServerTime`=VALUES(`ServerTime`)",
                (self._program_id(), self.serial, get_local_ip(), file_name,
                 len(png), png,
                 now.strftime("%Y-%m-%d %H:%M:%S"),
                 now.strftime("%Y-%m-%d %H:%M:%S")))
            self.mysql_conn.commit()
            cursor.close()
            return True
        except MySQLError as e:
            logger.error(f"Не удалось записать скриншот в MySQL: {e}")
            try:
                self.mysql_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return False

    # ---------------------------------------------------------------- очистка
    def _cleanup_retention(self) -> None:
        """Удаляет скриншоты и строки статуса старше retention_days."""
        if self.retention_days <= 0:
            return
        # файлы
        try:
            cutoff = time.time() - self.retention_days * 86400
            removed = 0
            if os.path.isdir(self.directory):
                for name in os.listdir(self.directory):
                    p = os.path.join(self.directory, name)
                    try:
                        if name.lower().endswith(".png") and os.path.isfile(p) \
                           and os.path.getmtime(p) < cutoff:
                            os.remove(p)
                            removed += 1
                    except OSError:
                        continue
            if removed:
                logger.info(f"Очистка скриншотов: удалено файлов {removed} "
                            f"(старше {self.retention_days} дн.)")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Очистка файлов скриншотов не удалась: {e}")
        # строки MySQL (свои — по Program_ID): w2200_status и журнал
        # w2200_screens; формат DateTime «ГГГГ-ММ-ДД ЧЧ:ММ:СС» сортируется
        # строковым сравнением корректно
        try:
            if self._ensure_mysql():
                cursor = self.mysql_conn.cursor()
                pid = self._program_id()
                cutoff = (datetime.datetime.now()
                          - datetime.timedelta(days=self.retention_days)
                          ).strftime("%Y-%m-%d %H:%M:%S")
                cursor.execute(
                    f"DELETE FROM {TABLE_STATUS} WHERE `Program_ID`=%s "
                    "AND `DateTime` < %s",
                    (pid, cutoff))
                cursor.execute(
                    f"DELETE FROM {TABLE_SCREENS} WHERE `Program_ID`=%s "
                    "AND `DateTime` < %s",
                    (pid, cutoff))
                self.mysql_conn.commit()
                cursor.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Очистка строк {TABLE_STATUS}/{TABLE_SCREENS} не удалась: {e}")

    # -------------------------------------------------------------------- run
    def run(self) -> None:
        self.started_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        server_ok = self._setup()
        logger.info("Старт цикла скриншотов TCH2200: интервал %s мин, папка %s%s",
                    self.interval_min, self.directory,
                    "" if server_ok else " (серверное отражение недоступно, "
                                         "повтор подключения на каждом цикле)")
        while not self._stop_event.is_set():
            self._run_now.clear()
            self._cycle()
            self._next_run_at = time.time() + self.interval_min * 60
            self._run_now.wait(self.interval_min * 60)
            if self._stop_event.is_set():
                break
            # при первом успешном подключении к БД донастраиваемся;
            # WARNING «настройки из БД недоступны» не спамим на каждом цикле
            if not server_ok and self.settings == {}:
                prev_level = logger.level
                logger.setLevel(logging.ERROR)
                try:
                    server_ok = self._setup()
                finally:
                    logger.setLevel(prev_level)
                if server_ok:
                    logger.info("Соединение с MySQL (скриншоты) восстановлено; "
                                f"интервал {self.interval_min} мин, папка {self.directory}")
        logger.info("Цикл скриншотов TCH2200 остановлен.")
        try:
            if self.mysql_conn and self.mysql_conn.is_connected():
                self.mysql_conn.close()
        except Exception:  # noqa: BLE001
            pass


def build_screen_worker(settings_file: str = "settings.cfg") -> ScreenShotWorker:
    """Создать ScreenShotWorker из settings.cfg (как build_worker)."""
    from config_loader import read_or_create_settings
    config = read_or_create_settings(settings_file)
    return ScreenShotWorker(config, settings_file)
