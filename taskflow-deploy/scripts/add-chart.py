#!/usr/bin/env python3
"""Добавляет под видео стратегии живой график: сколько подов какой версии отвечает.

По оси X — время, по оси Y — сколько подов отвечало на запросы (за 1 с, в Canary за 3 с),
цвет — версия: 2.1.0 голубым, 2.2.0 зелёным (как в терминале). Данные — из журнала
Envoy (logs/N-*.envoy.log): в нём время, версия и имя пода у каждого ответа.
Для Shadow пунктиром — поды 2.2.0, которые получают копии (по logs/5-shadow.app.log).
График открывается слева направо синхронно с записью терминала: время видео
сопоставляется с временем записи по screencast/N-*.cast (agg сжимает паузы длиннее 2 с).

Нужны matplotlib и ffmpeg:
  python3 -m venv .venv && .venv/bin/pip install matplotlib
  .venv/bin/python scripts/add-chart.py              # все стратегии
  .venv/bin/python scripts/add-chart.py 3-canary     # одна
  .venv/bin/python scripts/add-chart.py --sample 1-rolling 60 --out кадр.png   # один кадр
Исходное видео сохраняется как screencast/raw/N-*.mp4, результат — screencast/N-*.mp4.
"""
import argparse
import io
import json
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.dates import DateFormatter  # noqa: E402
from PIL import Image  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NAMES = ['1-rolling', '2-blue-green', '3-canary', '4-ab-testing', '5-shadow']
W, H, FPS = 1920, 360, 5          # размер полосы графика и частота его обновления
IDLE = 2.0                        # --idle-time-limit у asciinema/agg в record.sh
BG = '#272822'                    # фон терминала monokai — график в тон видео
COLORS = {'2.1.0': '#66d9ef', '2.2.0': '#a6e22e'}  # те же цвета, что у версий в терминале
LABELS = {'2.1.0': 'поды 2.1.0 (было)', '2.2.0': 'поды 2.2.0 (выкатываем)'}
TITLES = {
    '1-rolling': 'Rolling: поды 2.1.0 заменяются на 2.2.0 по одному',
    '2-blue-green': 'Blue/Green: трафик целиком уходит на поды green (2.2.0) и целиком возвращается на blue',
    '3-canary': 'Canary: отвечают обе версии, на шаге 0/100 остаются только поды 2.2.0',
    '4-ab-testing': 'A/B: отвечают обе версии — каждая своей группе пользователей',
    '5-shadow': 'Shadow: клиентам отвечают поды 2.1.0, поды 2.2.0 получают только копии',
}

STRIP = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
TRAFFIC = re.compile(r'(\d\d:\d\d:\d\d)\s+\S*\s*2\.[12]\.0')


def cast_timeline(name):
    """Пары (время видео, реальное время) для каждого события записи терминала."""
    lines = (ROOT / 'screencast' / f'{name}.cast').read_text(encoding='utf-8').splitlines()
    start = json.loads(lines[0])['timestamp']
    real, video, points, events = float(start), 0.0, [], []
    for line in lines[1:]:
        if not line or line.startswith('#'):
            continue
        interval, kind, data = json.loads(line)
        real += interval
        # agg обрезает паузы длиннее IDLE, в том числе перед первым кадром.
        video += min(interval, IDLE)
        points.append((video, real))
        if kind == 'o':
            events.append((real, STRIP.sub('', data)))
    # Время начала в заголовке записи округлено до секунды. Уточняем его по строкам
    # traffic.py: строка «ЧЧ:ММ:СС 2.1.0 …» печатается, когда эта секунда закончилась.
    shifts = []
    for real_t, text in events:
        for m in TRAFFIC.finditer(text):
            h, mi, se = map(int, m.group(1).split(':'))
            day = datetime.fromtimestamp(real_t, timezone.utc).replace(hour=h, minute=mi, second=se, microsecond=0)
            shifts.append(day.timestamp() + 1 - real_t)
    if shifts:
        shift = sorted(shifts)[len(shifts) // 2]
        if abs(shift) < 5:
            points = [(v, r + shift) for v, r in points]
            events = [(r + shift, t) for r, t in events]
    return points, events


def real_at(points, t):
    """Реальное время, которое показывает видео в момент t."""
    prev_v, prev_r = points[0]
    for v, r in points[1:]:
        if v >= t:
            return prev_r + min(t - prev_v, r - prev_r)
        prev_v, prev_r = v, r
    return prev_r + (t - prev_v)


# Под считается «отвечающим», если ответил хотя бы раз за последние N секунд. В Canary на шаге
# 90/10 новой версии достаётся 2 запроса в секунду на 2 пода, и за одну секунду под может
# случайно не получить ни одного — поэтому окно 3 с. Остальным хватает 1 с: так видно,
# что переключение мгновенное.
WINDOW = {'3-canary': 3}


def stamp(text):
    return int(datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp())


def window_counts(seen, window=1):
    """{секунда: {версия: множество подов}} → {секунда: {версия: сколько подов за последние WINDOW с}}."""
    if not seen:
        return {}, []
    lo, hi = min(seen), max(seen)
    out = {}
    for s in range(lo, hi + 1):
        pods = defaultdict(set)
        for back in range(window):
            for version, names in seen.get(s - back, {}).items():
                pods[version] |= names
        out[s] = {v: len(p) for v, p in pods.items()}
    return out, list(range(lo, hi + 1))


def answering_pods(name):
    """Сколько подов каждой версии отвечало клиентам — по журналу Envoy (поле served_by)."""
    seen = defaultdict(lambda: defaultdict(set))
    for line in (ROOT / 'logs' / f'{name}.envoy.log').read_text().splitlines():
        e = json.loads(line)
        if e.get('app_version') and e.get('served_by') and 0 < e['response_code'] < 500:
            seen[stamp(e['start_time'])][e['app_version']].add(e['served_by'])
    return window_counts(seen, WINDOW.get(name, 1))


def shadow_pods(name):
    """Для Shadow: сколько подов новой версии получало копии запросов — по логам приложения."""
    seen = defaultdict(lambda: defaultdict(set))
    for line in (ROOT / 'logs' / f'{name}.app.log').read_text(errors='replace').splitlines():
        m = re.match(r'\[pod/([^/]+)/', line)
        brace = line.find('{')
        if not m or brace < 0 or 'taskflow-shadow' not in m.group(1):
            continue
        e = json.loads(line[brace:])
        if e.get('message') == 'request' and e.get('path') not in ('/api/health', '/api/ready'):
            seen[stamp(e['timestamp'])]['2.2.0'].add(m.group(1))
    counts, _ = window_counts(seen)
    return {s: c.get('2.2.0', 0) for s, c in counts.items()}


def render(name):
    """Рисует полный график и пустую подложку с теми же осями; возвращает картинки и перевод времени в пиксели."""
    pods, seconds = answering_pods(name)
    copies = shadow_pods(name) if name == '5-shadow' else {}
    lo, hi = seconds[0] - 2, seconds[-1] + 3
    xs = list(range(lo, hi))
    stamps = [datetime.fromtimestamp(s, timezone.utc) for s in xs]
    versions = [v for v in ('2.1.0', '2.2.0') if any(pods[s].get(v) for s in seconds)]
    top = max(sum(pods.get(s, {}).values()) + copies.get(s, 0) for s in xs)
    width = 1 / 86400 * 0.92

    def figure(with_data):
        fig = plt.figure(figsize=(W / 100, H / 100), dpi=100, facecolor=BG)
        ax = fig.add_axes((0.045, 0.16, 0.74, 0.68), facecolor=BG)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
        for side in ('left', 'bottom'):
            ax.spines[side].set_color('#75715e')
        ax.tick_params(colors='#cfcfc2', labelsize=13)
        ax.xaxis.set_major_formatter(DateFormatter('%H:%M:%S'))
        ax.set_xlim(stamps[0], stamps[-1])
        ax.set_ylim(0, top + 0.6)
        ax.set_yticks(range(0, top + 1))
        ax.set_ylabel('подов отвечает', color='#cfcfc2', fontsize=13)
        ax.grid(axis='y', color='#3e3d32')
        fig.text(0.045, 0.9, TITLES[name], color='#f8f8f2', fontsize=17, weight='bold')
        handles, bottom = [], [0] * len(xs)
        for v in versions:
            ys = [pods.get(s, {}).get(v, 0) for s in xs]
            handles.append(ax.bar(stamps, ys if with_data else [0] * len(xs), bottom=bottom, width=width,
                                  align='edge', color=COLORS[v], label=LABELS[v]))
            bottom = [b + y for b, y in zip(bottom, ys)]
        if copies:
            # Поды shadow клиентам не отвечают: показываем их штриховкой поверх тех, кто отвечает.
            ys = [copies.get(s, 0) for s in xs]
            handles.append(ax.bar(stamps, ys if with_data else [0] * len(xs), bottom=bottom, width=width,
                                  align='edge', color=BG, edgecolor=COLORS['2.2.0'], hatch='///', linewidth=0,
                                  label='поды 2.2.0: только копии,\nответы выброшены'))
        leg = ax.legend(handles=handles, loc='upper left', bbox_to_anchor=(1.01, 1.0), frameon=False,
                        fontsize=14, handlelength=1.6)
        for text in leg.get_texts():
            text.set_color('#f8f8f2')
        fig.canvas.draw()
        return fig, ax.transData

    images = []
    for with_data in (True, False):
        fig, to_px = figure(with_data)
        buf = io.BytesIO()
        fig.savefig(buf, format='png', facecolor=BG)
        plt.close(fig)
        images.append(Image.open(io.BytesIO(buf.getvalue())).convert('RGB'))
        x0 = to_px.transform((matplotlib.dates.date2num(stamps[0]), 0))[0]
        x1 = to_px.transform((matplotlib.dates.date2num(stamps[-1]), 0))[0]
        y_top = H - to_px.transform((0, top + 0.6))[1]
        y_bot = H - to_px.transform((0, 0))[1]
    span = (x0, x1, xs[0], xs[-1], int(y_top), int(y_bot) + 1)
    return images[0], images[1], span


def frame(full, empty, span, real):
    """Кадр: данные до текущего момента, дальше пусто, плюс вертикальная линия «сейчас»."""
    x0, x1, t0, t1, y_top, y_bot = span
    img = empty.copy()
    if real > t0:
        cut = int(min(x1, x0 + (x1 - x0) * (real - t0) / (t1 - t0)))
        img.paste(full.crop((0, 0, cut, H)), (0, 0))
        if real < t1:
            for y in range(y_top, y_bot):
                for dx in (0, 1, 2):
                    img.putpixel((min(cut + dx, W - 1), y), (248, 248, 242))
    return img


def duration(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)],
                         capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def height(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=height',
                          '-of', 'csv=p=0', str(path)], capture_output=True, text=True, check=True).stdout
    return int(out.strip())


def build(name):
    raw = ROOT / 'screencast' / 'raw' / f'{name}.mp4'
    out = ROOT / 'screencast' / f'{name}.mp4'
    raw.parent.mkdir(exist_ok=True)
    # Видео высотой 1080 — свежая запись из record.sh, без графика: она и есть исходник.
    if not raw.exists() or height(out) == 1080:
        shutil.copy2(out, raw)
    points, _ = cast_timeline(name)
    full, empty, span = render(name)
    total = duration(raw)
    n = int(total * FPS) + 1
    ffmpeg = subprocess.Popen(
        ['ffmpeg', '-y', '-loglevel', 'error', '-i', str(raw),
         '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
         '-filter_complex', '[1:v]fps=25[c];[0:v][c]vstack=inputs=2,format=yuv420p[v]',
         '-map', '[v]', '-c:v', 'libx264', '-crf', '23', '-preset', 'fast', '-t', f'{total:.2f}',
         '-movflags', '+faststart', str(out)], stdin=subprocess.PIPE)
    for i in range(n):
        ffmpeg.stdin.write(frame(full, empty, span, real_at(points, i / FPS)).tobytes())
    ffmpeg.stdin.close()
    if ffmpeg.wait() != 0:
        sys.exit(f'ffmpeg не собрал {out}')
    print(f'{out.relative_to(ROOT)}: {total:.0f} с, 1920×{1080 + H}')


def concat():
    """screencast/all-strategies.mp4 — все пять подряд, как и раньше."""
    lst = ROOT / 'screencast' / 'raw' / 'list.txt'
    lst.write_text(''.join(f"file '{ROOT / 'screencast' / n}.mp4'\n" for n in NAMES))
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', str(lst),
                    '-c', 'copy', '-movflags', '+faststart', str(ROOT / 'screencast' / 'all-strategies.mp4')], check=True)
    lst.unlink()
    print('screencast/all-strategies.mp4')


def sample(name, at, dest):
    points, _ = cast_timeline(name)
    full, empty, span = render(name)
    src = ROOT / 'screencast' / 'raw' / f'{name}.mp4'
    src = src if src.exists() else ROOT / 'screencast' / f'{name}.mp4'
    shot = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(at), '-i', str(src), '-frames:v', '1',
                           '-f', 'image2pipe', '-vcodec', 'png', '-'], capture_output=True, check=True).stdout
    top = Image.open(io.BytesIO(shot)).convert('RGB')
    img = Image.new('RGB', (W, 1080 + H))
    img.paste(top, (0, 0))
    img.paste(frame(full, empty, span, real_at(points, at)), (0, 1080))
    img.save(dest)
    print(dest)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('names', nargs='*')
    p.add_argument('--sample', nargs=2, metavar=('NAME', 'SECOND'))
    p.add_argument('--out', default='sample.png')
    a = p.parse_args()
    if a.sample:
        sample(a.sample[0], float(a.sample[1]), a.out)
    else:
        for name in a.names or NAMES:
            build(name)
        if not a.names:
            concat()
