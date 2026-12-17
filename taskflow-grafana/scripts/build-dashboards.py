#!/usr/bin/env python3
"""Build the application dashboard and adapt Grafana.com dashboard 9628/r8."""
import copy
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'k8s/monitoring/dashboards'
DS = {'type': 'prometheus', 'uid': 'victoriametrics'}
API = 'job="taskflow",route=~"/api/(projects|tasks).*|unmatched"'
POD = 'job="taskflow",pod=~"$pod"'
TOTAL = f'sum(rate(http_request_duration_seconds_count{{{API}}}[$__rate_interval]))'
ERRORS = f'(sum(rate(http_request_duration_seconds_count{{{API},status_code=~"5.."}}[$__rate_interval])) or on() (0 * {TOTAL}))'


def target(expr, legend='', instant=False):
    return {'expr': expr, 'legendFormat': legend, 'instant': instant,
            'range': not instant, 'editorMode': 'code', 'datasource': DS}


def panel(pid, title, pos, queries, unit='short', kind='timeseries', description='', thresholds=None, decimals=None,
          overrides=None, mappings=None, axis_min=0):
    defaults = {'unit': unit, 'color': {'mode': 'palette-classic'}, 'noValue': 'Нет данных'}
    if decimals is not None:
        defaults['decimals'] = decimals
    if thresholds:
        defaults['thresholds'] = {'mode': 'absolute', 'steps': [
            {'color': color, 'value': value} for color, value in thresholds]}
    if mappings:
        defaults['mappings'] = mappings
    if kind == 'timeseries':
        # Ось от нуля: иначе Grafana растягивает колебания 8→13 на всю высоту и они выглядят как скачки.
        if axis_min is not None:
            defaults['min'] = axis_min
        # spanNulls 60000: пропуск в одну-две точки (минута) соединяется линией,
        # а длинный провал — время, когда метрики не собирались, — остаётся разрывом.
        defaults['custom'] = {'drawStyle': 'line', 'lineInterpolation': 'linear',
                              'lineWidth': 2, 'fillOpacity': 10, 'showPoints': 'never',
                              'spanNulls': 60000, 'axisCenteredZero': False,
                              'thresholdsStyle': {'mode': 'dashed' if thresholds else 'off'}}
        options = {'legend': {'displayMode': 'table', 'placement': 'bottom',
                               'calcs': ['lastNotNull'], 'showLegend': True},
                   'tooltip': {'mode': 'multi', 'sort': 'desc'}}
    else:
        defaults['color'] = {'mode': 'thresholds' if thresholds else 'fixed', 'fixedColor': 'blue'}
        options = {'reduceOptions': {'calcs': ['lastNotNull'], 'fields': '', 'values': False},
                   'orientation': 'horizontal', 'textMode': 'auto', 'colorMode': 'value',
                   'graphMode': 'none', 'justifyMode': 'auto'}
    for i, query in enumerate(queries):
        query['refId'] = chr(65 + i)
    x, y, w, h = pos
    return {'id': pid, 'title': title, 'description': description, 'type': kind,
            'datasource': DS, 'gridPos': {'x': x, 'y': y, 'w': w, 'h': h},
            'fieldConfig': {'defaults': defaults, 'overrides': overrides or []},
            'options': options, 'targets': queries}


# Оформление отдельных линий графика по букве запроса (A, B, C…).
def paint(ref, color):
    return {'matcher': {'id': 'byFrameRefID', 'options': ref},
            'properties': [{'id': 'color', 'value': {'mode': 'fixed', 'fixedColor': color}}]}


def dashed(ref, color='red'):
    """Линия-ориентир (цель, лимит): пунктир без заливки, с подписью в легенде."""
    return {'matcher': {'id': 'byFrameRefID', 'options': ref},
            'properties': [{'id': 'color', 'value': {'mode': 'fixed', 'fixedColor': color}},
                           {'id': 'custom.lineStyle', 'value': {'fill': 'dash', 'dash': [10, 10]}},
                           {'id': 'custom.fillOpacity', 'value': 0}]}


# 1 → «работает», 0 → «не работает»: карточка читается без знания, что значит 1.
YES_NO = [{'type': 'value', 'options': {'1': {'text': 'работает', 'color': 'green', 'index': 0},
                                        '0': {'text': 'не работает', 'color': 'red', 'index': 1}}}]


def row(pid, title, y):
    return {'id': pid, 'title': title, 'type': 'row', 'collapsed': False,
            'gridPos': {'x': 0, 'y': y, 'w': 24, 'h': 1}, 'panels': []}


def quantile(q):
    return f'histogram_quantile({q}, sum by (le) (rate(http_request_duration_seconds_bucket{{{API}}}[$__rate_interval])))'


def by_status(pattern):
    """Запросов в секунду с кодом ответа по шаблону; 0, если таких не было, но трафик есть."""
    return (f'(sum(rate(http_request_duration_seconds_count{{{API},status_code=~"{pattern}"}}[$__rate_interval]))'
            f' or on() (0 * {TOTAL}))')


# Имена сценариев пробера и причин сбоя — по-русски в легенде.
PROBES = [('list_projects', 'открыть список проектов'),
          ('task_lifecycle', 'путь задачи: создать → в работу → готово → удалить')]
REASONS = [('timeout', 'нет ответа вовремя'), ('connection', 'не удалось подключиться'),
           ('server_error', 'ошибка сервера (5xx)'), ('unexpected_status', 'не тот код ответа'),
           ('invalid_body', 'неправильный ответ')]
PROBER = 'job="taskflow-prober"'


def probe_success(probe):
    return (f'sum(rate(prober_probe_runs_total{{{PROBER},probe="{probe}",result="success"}}[5m]))'
            f' / sum(rate(prober_probe_runs_total{{{PROBER},probe="{probe}"}}[5m]))')


def application():
    panels = [row(100, '01 · Работает ли приложение — RED: сколько запросов, сколько ошибок, как быстро', 0)]
    stats = [
        (1, 'Живых реплик', 'sum(up{job="taskflow"})', 'short',
         'Сколько реплик приложения vmagent смог опросить в последний раз. Должно быть 2. '
         'Метрику up создаёт сам vmagent: 1 — забрал метрики, 0 — не смог.',
         [('red', None), ('orange', 1), ('green', 2)], 0, None),
        (2, 'Запросов в секунду', TOTAL, 'reqps',
         'RED · Rate. Сколько запросов к API приходит в секунду, обе реплики вместе. '
         'Проверки здоровья от Kubernetes (/api/health, /api/ready) и статика не считаются.',
         None, 2, None),
        (3, 'Ошибок сервера', f'{ERRORS} / {TOTAL}', 'percentunit',
         'RED · Errors. Какая доля ответов — ошибка сервера (коды 500–599). '
         'Жёлтая от 1 %, красная от 5 %. Ошибки клиента (4xx) сюда не входят.',
         [('green', None), ('orange', .01), ('red', .05)], 2, None),
        (4, 'Время ответа', quantile(.95), 's',
         'RED · Duration. 95 запросов из 100 отвечают быстрее этого времени (95-й перцентиль, p95). '
         'Жёлтая от 250 мс — это цель из ДЗ 5, красная от 1 с.',
         [('green', None), ('orange', .25), ('red', 1)], 1, None),
        (5, 'База данных', 'min(pg_up{job="postgres"})', 'short',
         'Жива ли PostgreSQL — главная зависимость: все данные приложения лежат в ней. '
         'Метрика pg_up от экспортера: 1 — подключился к базе и выполнил запрос.',
         [('red', None), ('green', 1)], 0, YES_NO),
        (6, 'Пробер', 'min(up{job="taskflow-prober"})', 'short',
         'Удаётся ли забирать метрики пробера. Если пробер не работает, SLA ниже перестаёт '
         'считаться — это проверка самого измерителя.',
         [('red', None), ('green', 1)], 0, YES_NO),
    ]
    for i, (pid, title, expr, unit, desc, thresholds, decimals, mappings) in enumerate(stats):
        panels.append(panel(pid, title, (i * 4, 1, 4, 4), [target(expr, instant=True)], unit, 'stat', desc,
                            thresholds, decimals, mappings=mappings))
    panels += [
        panel(7, 'Запросов в секунду: успешные и с ошибками', (0, 5, 8, 8),
              [target(by_status('2..'), 'успешные (2xx)'),
               target(by_status('4..'), 'ошибка в запросе клиента (4xx)'),
               target(by_status('5..'), 'ошибка сервера (5xx)')], 'reqps',
              description='Тот же поток запросов, разделённый по результату. 4xx — клиент попросил '
                          'то, чего нет (например, 404); на стенде их нарочно делает пробер.',
              overrides=[paint('A', 'green'), paint('B', 'orange'), paint('C', 'red')]),
        panel(8, 'Доля ошибок, %', (8, 5, 8, 8),
              [target(f'{ERRORS} / {TOTAL}', 'ошибки сервера (5xx)'),
               target(f'{by_status("4..")} / {TOTAL}', 'ошибки клиента (4xx)')], 'percentunit',
              description='Доля, а не штуки: при росте трафика число ошибок растёт само, а доля — нет. '
                          'Около 12 % 4xx — это пробер: он проверяет, что удалённая задача отвечает 404.',
              overrides=[paint('A', 'red'), paint('B', 'orange')]),
        panel(9, 'Время ответа', (16, 5, 8, 8),
              [target(quantile(.5), 'обычный запрос (p50)'),
               target(quantile(.95), '95 из 100 быстрее (p95)')], 's',
              description='Сколько ждёт пользователь. p50 — половина запросов быстрее этого времени, '
                          'p95 — 95 из 100. Цель из ДЗ 5 — 250 мс; линию цели на график не ставим: '
                          'реальные 5–10 мс рядом с ней сплющились бы у самого дна.',
              overrides=[paint('A', 'green'), paint('B', 'orange')]),
        row(101, '02 · Процесс Python — USE: насколько заняты процессор, память и файлы', 13),
        panel(10, 'Процессор: % одного ядра', (0, 14, 8, 8),
              [target(f'rate(process_cpu_seconds_total{{{POD}}}[$__rate_interval])', '{{pod}}')],
              'percentunit', decimals=1,
              description='USE · Utilization. Сколько процессора занимает каждая реплика: 100 % — одно ядро '
                          'целиком. Лимита по процессору у контейнера нет, поэтому меряем от ядра.'),
        panel(11, 'Память: занято из 256 МБ', (8, 14, 8, 8),
              [target(f'process_resident_memory_bytes{{{POD}}}', '{{pod}}'),
               target('vector(256 * 1024 * 1024)', 'лимит 256 МБ: выше — Kubernetes убьёт под')], 'bytes',
              description='USE · Utilization. Сколько оперативной памяти реально занимает процесс (RSS). '
                          'Лимит 256 МБ задан в манифесте k8s/app/20-app.yaml.',
              overrides=[dashed('B')]),
        panel(12, 'Открытые файлы и соединения', (16, 14, 8, 8),
              [target(f'process_open_fds{{{POD}}}', '{{pod}}')], 'short', decimals=0,
              description='USE · Saturation. Каждый открытый файл и каждое сетевое соединение занимают '
                          'один дескриптор. Лимит процесса — около миллиона (process_max_fds); если '
                          'дескрипторы кончатся, приложение перестанет принимать соединения.'),
        panel(13, 'Сборка мусора Python: раз в минуту', (0, 22, 12, 8),
              [target(f'sum by (pod) (rate(python_gc_collections_total{{{POD}}}[$__rate_interval])) * 60', '{{pod}}')],
              'short', decimals=1,
              description='Python сам время от времени убирает из памяти ненужные объекты. Частые '
                          'сборки объясняют всплески процессора и рост памяти.'),
        panel(14, 'Сколько процесс работает без перезапуска', (12, 22, 12, 8),
              [target(f'time() - process_start_time_seconds{{{POD}}}', '{{pod}}')], 's',
              description='Если линия упала к нулю — процесс перезапускался: падение, нехватка памяти '
                          'или выкатка новой версии.'),
        row(102, '03 · SLA — доступность глазами пользователя (пробер)', 30),
        panel(15, 'SLA пробера за 30 дней', (0, 31, 6, 5),
              [target('1 - slo:error_ratio:30d{slo="probes"}', instant=True)], 'percentunit', 'stat',
              'Главная панель по условию. Доля успешных проверок пробера за 30 дней: '
              '1 − неудачные / все. Красная, если ниже цели 99 %. Считает vmalert по правилам ДЗ 5.',
              [('red', None), ('green', .99)], 3),
        panel(16, 'Цель SLA', (6, 31, 6, 5),
              [target('scalar(sla:objective:ratio{slo="service"})', instant=True)], 'percentunit', 'stat',
              'Обещанная доступность — 99 %. Число берётся из правил ДЗ 5, а не вписано в дашборд.',
              None, 2),
        panel(17, 'SLA сервиса по минутам (ДЗ 5)', (12, 31, 6, 5),
              [target('1 - slo:error_ratio:30d{slo="service"}', instant=True)], 'percentunit', 'stat',
              'Другой способ из ДЗ 5: 1 − плохие минуты / 43 200 минут месяца. Минута плохая, если '
              'сломан хотя бы один SLI: пробер, ошибки 5xx, задержка или база. Минута, в которую о базе '
              'нет данных совсем, тоже плохая: так правило ловит удалённый под базы.',
              [('red', None), ('green', .99)], 3),
        panel(18, 'За сколько дней есть данные', (18, 31, 6, 5),
              [target('count_over_time(slo:events_total:increase1m{slo="probes"}[30d]) / 1440', instant=True)],
              'suffix: дн.', 'stat',
              'SLA называется «за 30 дней», но данные есть не за все 30. Здесь видно, за сколько дней '
              'они реально собраны: число минут с данными / 1440.',
              None, 2),
        panel(19, 'Проверки пробера: доля успешных за 5 минут', (0, 36, 8, 8),
              [target(probe_success(p), name) for p, name in PROBES]
              + [target('scalar(sla:objective:ratio{slo="service"})', 'цель 99 %')], 'percentunit',
              description='Пробер раз в 5 секунд ведёт себя как пользователь и проходит два сценария. '
                          'Линия — доля удачных за последние 5 минут. Красный пунктир — цель 99 %.',
              overrides=[dashed('C')], axis_min=None),
        panel(20, 'Сколько длится проверка (95 из 100 быстрее)', (8, 36, 8, 8),
              [target(f'histogram_quantile(0.95, sum by (le) (rate(prober_probe_duration_seconds_bucket{{{PROBER},probe="{p}"}}[$__rate_interval])))', name)
               for p, name in PROBES], 's',
              description='Время всего сценария целиком. Путь задачи — это семь запросов подряд, '
                          'поэтому он дольше одного запроса списка.'),
        panel(21, 'Почему проверки падают: сбоев в минуту', (16, 36, 8, 8),
              [target(f'sum(rate(prober_probe_failures_total{{{PROBER},reason="{r}"}}[$__rate_interval])) * 60', name)
               for r, name in REASONS], 'short', decimals=1,
              description='Если проверка упала — по какой причине. Помогает понять, что чинить: '
                          'сеть, само приложение или базу. В норме все линии на нуле.'),
        row(103, '04 · Что делают пользователи — бизнес-метрики', 44),
        panel(22, 'Создано задач в минуту', (0, 45, 8, 8),
              [target('sum(rate(taskflow_tasks_created_total{job="taskflow"}[$__rate_interval])) * 60', 'создано задач')],
              'short', decimals=1,
              description='Считается только после успешной записи в базу. На стенде задачи создаёт '
                          'пробер: одна каждые 5 секунд — 12 в минуту.'),
        panel(23, 'Завершено задач в минуту', (8, 45, 8, 8),
              [target('sum(rate(taskflow_task_status_transitions_total{job="taskflow",to="done"}[$__rate_interval])) * 60',
                      'переведено в «готово»')], 'short', decimals=1,
              description='Сколько задач перевели в статус «готово». Если создают, а не завершают, '
                          'что-то мешает пользователям довести дело до конца.'),
        panel(24, 'Проекты в минуту', (16, 45, 8, 8),
              [target('sum(rate(taskflow_projects_created_total{job="taskflow"}[$__rate_interval])) * 60', 'создано'),
               target('sum(rate(taskflow_projects_deleted_total{job="taskflow"}[$__rate_interval])) * 60', 'удалено')],
              'short', decimals=1,
              description='Пробер в каждом сценарии создаёт проект и в конце удаляет его, поэтому '
                          'линии совпадают.'),
    ]
    return {
        'id': None, 'uid': 'taskflow-overview', 'title': 'TaskFlow · приложение, Python и SLA',
        'description': 'ДЗ 7. Сверху вниз: работает ли приложение (RED), чем занят процесс Python (USE), '
                       'SLA по проберу и бизнес-метрики. Все данные — из VictoriaMetrics. '
                       'Наведи на значок (i) у панели — там объяснение.',
        'tags': ['taskflow', 'grafana-homework', 'RED', 'Python', 'SLA'],
        'schemaVersion': 39, 'version': 1, 'editable': True, 'timezone': 'Europe/Moscow',
        'time': {'from': 'now-1h', 'to': 'now'}, 'refresh': '15s', 'fiscalYearStartMonth': 0,
        'annotations': {'list': []}, 'panels': panels,
        'templating': {'list': [{'name': 'pod', 'label': 'Реплика', 'type': 'query',
                                'datasource': DS, 'query': 'label_values(up{job="taskflow"}, pod)',
                                'refresh': 1, 'includeAll': True, 'allValue': '.*', 'multi': True,
                                'current': {'text': 'All', 'value': '$__all'}, 'options': [], 'sort': 1}]},
        'links': [{'title': 'PostgreSQL Exporter ↗', 'type': 'link', 'url': '/d/taskflow-postgresql', 'keepTime': True},
                  {'title': 'SLI / SLO / SLA · ДЗ №5 ↗', 'type': 'link', 'url': '/d/taskflow-slo', 'keepTime': True}],
    }


def postgres():
    original = json.loads((ROOT / 'dashboards/upstream/postgresql-9628-r8.json').read_text())
    result = copy.deepcopy(original)
    result.update(id=None, uid='taskflow-postgresql', title='PostgreSQL Database · TaskFlow / импорт 9628',
                  schemaVersion=39, version=1, timezone='Europe/Moscow', refresh='15s',
                  description='Импорт Grafana.com 9628, revision 8 (Lucas Estienne). Адаптация меток service discovery и устаревших панелей под Grafana 13 / PostgreSQL 17; исходный JSON сохранён в dashboards/upstream/. CPU/RSS/FD здесь принадлежат экспортеру, не процессу PostgreSQL.',
                  time={'from': 'now-1h', 'to': 'now'}, tags=['postgresql', 'taskflow', 'imported-9628'])
    result.pop('__inputs', None)
    result.pop('__requires', None)
    result['annotations'] = {'list': []}
    result['links'] = [{'title': 'TaskFlow · приложение и SLA ↗', 'type': 'link', 'url': '/d/taskflow-overview', 'keepTime': True},
                       {'title': 'Оригинал · Grafana.com 9628 ↗', 'type': 'link', 'url': 'https://grafana.com/grafana/dashboards/9628-postgresql-database/', 'targetBlank': True}]
    def variable(name, label, query, default='All', multi=False):
        return {'name': name, 'label': label, 'type': 'query', 'datasource': DS,
                'query': query, 'refresh': 1, 'includeAll': multi, 'allValue': '.*' if multi else None,
                'multi': multi, 'current': {'text': default, 'value': '$__all' if default == 'All' else default}, 'options': [], 'sort': 1}
    result['templating'] = {'list': [
        variable('instance', 'Экспортер PostgreSQL', 'label_values(pg_up{job="postgres"}, instance)', multi=True),
        variable('datname', 'База данных', 'label_values(pg_stat_database_numbackends{job="postgres",instance=~"$instance"}, datname)', 'taskflow', True),
        variable('mode', 'Тип блокировки', 'label_values(pg_locks_count{job="postgres",instance=~"$instance"}, mode)', multi=True),
    ]}
    panels = []
    for old in result['panels']:
        if old['type'] == 'row':
            labels = {34: '01 · PostgreSQL и процесс экспортера', 32: '02 · Настройки PostgreSQL', 30: '03 · Работа базы данных / postgres-exporter'}
            panels.append(row(old['id'], labels[old['id']], old['gridPos']['y']))
            continue
        queries = []
        for item in old.get('targets', []):
            expr = item.get('expr', '')
            expr = re.sub(r'release="\$release",?\s*', '', expr)
            expr = expr.replace('instance="$instance"', 'instance=~"$instance"')
            expr = expr.replace('{', '{job="postgres",')
            expr = expr.replace('[5m]', '[$__rate_interval]').replace('SUM(', 'sum(')
            expr = re.sub(r'\s*!=\s*0', '', expr)
            queries.append(target(expr, item.get('legendFormat') or old['title'], old['type'] == 'singlestat'))
        pos = old['gridPos']
        unit = old.get('format', old.get('yaxes', [{}])[0].get('format', 'short'))
        if old['id'] in (10, 11, 12):
            unit = 'short'
        kind = 'stat' if old['type'] == 'singlestat' else 'timeseries'
        replacement = panel(old['id'], old['title'], (pos['x'], pos['y'], pos['w'], max(pos['h'], 4) if kind == 'stat' else pos['h']), queries, unit,
                            kind, 'Импортированный дашборд 9628/r8; запрос адаптирован к меткам vmagent (job=postgres, instance).')
        panels.append(replacement)
    by_id = {p['id']: p for p in panels}
    def replace(pid, title, queries, unit, desc):
        p = by_id[pid]
        by_id[pid] = panel(pid, title, tuple(p['gridPos'][key] for key in ('x', 'y', 'w', 'h')),
                          queries, unit, p['type'], desc)
    replace(36, 'PostgreSQL · UP', [target('min(pg_up{job="postgres",instance=~"$instance"})', instant=True)], 'short', 'Вместо pg_static (отсутствует в этой конфигурации экспортера) показан реальный pg_up. 1 — БД отвечает.')
    replace(28, 'Экспортер · время работы', [target('time() - min(process_start_time_seconds{job="postgres",instance=~"$instance"})', instant=True)], 's', 'Процесс postgres-exporter, не postmaster. Коллектор postmaster в стенде не включён.')
    replace(22, 'Экспортер · CPU, ядра', [target('rate(process_cpu_seconds_total{job="postgres",instance=~"$instance"}[$__rate_interval])', '{{instance}}')], 'short', 'process_* принадлежат экспортеру. Здесь число занятых CPU-ядер; это не CPU самого PostgreSQL.')
    replace(24, 'Экспортер · RSS и виртуальная память', [target('process_resident_memory_bytes{job="postgres",instance=~"$instance"}', 'RSS'), target('process_virtual_memory_bytes{job="postgres",instance=~"$instance"}', 'virtual')], 'bytes', 'Память — gauge: показывается значение, не rate(). Это память postgres-exporter.')
    replace(26, 'Экспортер · открытые дескрипторы', [target('process_open_fds{job="postgres",instance=~"$instance"}', '{{instance}}')], 'short', 'Дескрипторы процесса postgres-exporter.')
    replace(64, 'Buffers · bgwriter / с', [target('rate(pg_stat_bgwriter_buffers_alloc_total{job="postgres",instance=~"$instance"}[$__rate_interval])', 'allocated'), target('rate(pg_stat_bgwriter_buffers_clean_total{job="postgres",instance=~"$instance"}[$__rate_interval])', 'cleaned')], 'ops', 'В PostgreSQL 17 часть статистики перемещена из bgwriter в checkpointer. Оставлены метрики реально включённых коллекторов, без пустых старых рядов.')
    replace(70, 'I/O PostgreSQL · время чтения / записи', [target('rate(pg_stat_database_blk_read_time{job="postgres",instance=~"$instance",datname=~"$datname"}[$__rate_interval]) / 1000', '{{datname}} · read'), target('rate(pg_stat_database_blk_write_time{job="postgres",instance=~"$instance",datname=~"$datname"}[$__rate_interval]) / 1000', '{{datname}} · write')], 's', 'Вместо отсутствующих legacy checkpoint-метрик — доступные blk_read_time / blk_write_time (мс преобразованы в секунды). Если track_io_timing выключен, ноль ожидаем и не означает нулевую физическую задержку диска.')
    # Увеличенные stat-панели не должны перекрывать следующий ряд.
    for p in by_id.values():
        y = p['gridPos']['y']
        if y >= 3:
            p['gridPos']['y'] += 2
        if y >= 14:
            p['gridPos']['y'] += 1
    result['panels'] = [by_id[p['id']] for p in panels]
    return result


if __name__ == '__main__':
    OUT.mkdir(parents=True, exist_ok=True)
    for name, dashboard in [('taskflow-overview.json', application()), ('postgresql-exporter.json', postgres())]:
        (OUT / name).write_text(json.dumps(dashboard, ensure_ascii=False, indent=2) + '\n')
        print(name, '—', sum(p['type'] != 'row' for p in dashboard['panels']), 'панелей')
