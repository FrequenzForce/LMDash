#!/usr/bin/env python3
"""LM Studio dashboard: local only, standard library only.   python3 server.py"""
import argparse
import http.server
import json
import mimetypes
import os
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

import backup
import ingest

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, 'static')


def lmstudio_home():
    if os.environ.get('LMSTUDIO_HOME'):
        return os.path.expanduser(os.environ['LMSTUDIO_HOME'])
    try:
        with open(os.path.expanduser('~/.lmstudio-home-pointer')) as f:
            return f.read().strip()
    except OSError:
        return os.path.expanduser('~/.lmstudio')


def lmstudio_config(home):
    try:
        with open(os.path.join(home, '.internal', 'http-server-config.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Collector(threading.Thread):
    """Tails the logs and asks LM Studio which models exist and are loaded."""

    def __init__(self, db_path, home, backups):
        super().__init__(daemon=True)
        self.db_path, self.home, self.backups = db_path, home, backups
        self.backup = {'last': None, 'error': None}
        self.lock = threading.Lock()
        self.last_view = 0
        self.snapshot = {'active': [], 'queued': 0, 'last_log': None, 'backfilling': 'starting', 'error': None}
        self.api = {'up': None, 'port': None, 'models': [], 'checked': None}

    def run(self):
        ing = ingest.Ingester(self.db_path, os.path.join(self.home, 'server-logs'))
        threading.Thread(target=self.poll_api, daemon=True).start()
        threading.Thread(target=self.poll_backup, daemon=True).start()
        reconciled = None
        while True:
            error = None
            try:
                ing.poll(self.backfilling if self.snapshot['backfilling'] else None)
                api = self.api
                if api['up'] and api['checked'] != reconciled:
                    reconciled = api['checked']
                    loaded = {i['id'] for m in api['models'] for i in m['loaded_instances']}
                    mlx = [{'id': i['id'], 'key': m['key'], 'ctx': i['config'].get('context_length'),
                            'slots': i['config'].get('parallel')}
                           for m in api['models'] for i in m['loaded_instances']
                           if m['format'] == 'mlx' or i.get('engine') == 'splash']
                    engines = {i['id']: i.get('engine') for m in api['models'] for i in m['loaded_instances']}
                    splash = {i for i, e in engines.items() if e == 'splash'} if all(engines.values()) else None
                    ing.reconcile(loaded, time.time(), mlx, splash)
            except Exception as e:  # keep tailing; surface the problem in the UI
                traceback.print_exc()
                error = '%s: %s' % (type(e).__name__, e)
            self.publish(ing, error)
            time.sleep(1)

    def backfilling(self, name):
        self.snapshot = dict(self.snapshot, backfilling=name)

    def publish(self, ing, error):
        names = {i['id']: i['model'] or os.path.basename(i['path']) for i in ing.live}
        active = [{
            'model': names.get(t['inst'], 'unknown'), 'slot': t['slot'], 'started': t['ts'],
            'output': t.get('gen', 0), 'tps': t.get('tps'), 'progress': t.get('progress', 0),
            'messages': t['req'] and t['req']['messages'], 'source': 'api' if t['req'] else 'app',
        } for t in ing.tasks.values()]
        active += [{  # MLX and Splash: no slot, and no token count (None) once generating
            'model': t['model'] or 'unknown', 'slot': None, 'started': t['ts'], 'output': 0 if t['read'] is None else None,
            'tps': None, 'progress': t['progress'], 'generating_since': t['read'],
            'messages': t['req'] and t['req']['messages'], 'source': 'api' if t['req'] else 'app',
        } for t in ing.mlx + ing.splash]
        self.snapshot = {
            'active': sorted(active, key=lambda a: a['started']),
            'queued': sum(1 for p in ing.pending if ing.ts - p['ts'] < ingest.PENDING_TTL),
            'last_log': ing.ts or None, 'backfilling': None, 'error': error}

    def poll_backup(self):
        while self.snapshot['backfilling']:
            time.sleep(1)  # don't back up a half-read history
        while True:
            error = None
            try:
                made = backup.run_if_due(self.db_path, self.backups)
                if made:
                    print('Backed up to', made, flush=True)
            except Exception as e:
                traceback.print_exc()
                error = '%s: %s' % (type(e).__name__, e)
            self.backup = {'last': backup.last_time(self.backups), 'error': error}
            time.sleep(3600)

    def poll_api(self):
        # Each check makes LM Studio log two lines, so go slow when nobody is looking.
        while True:
            self.check_api()
            for _ in range(300):
                time.sleep(1)
                watched = time.time() - self.last_view < 30
                if watched and time.time() - self.api['checked'] >= 15:
                    break

    def check_api(self):
        # The two variables are for Docker, where LM Studio is on another host.
        port = int(os.environ.get('LMSTUDIO_PORT') or lmstudio_config(self.home).get('port', 1234))
        url = 'http://%s:%d/api/v1/models' % (os.environ.get('LMSTUDIO_HOST', '127.0.0.1'), port)
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                models, up = json.load(r)['models'], True
        except Exception:
            models, up = [dict(m, loaded_instances=[]) for m in self.api['models']], False
        self.api = {'up': up, 'port': port, 'models': models, 'checked': time.time()}


# ---- queries ----

def busy_seconds(rows, lo, hi):
    """Length of the union of request intervals: time with at least one request running."""
    total, end = 0, lo
    for a, b in rows:
        a, b = max(a, end), min(b, hi)
        if b > a:
            total += b - a
            end = b
    return total


# `uncounted` requests finished without LM Studio saying how much they wrote (MLX, streamed).
# Speeds keep 0 ms rows: MLX timings are whole seconds, and dropping the zeros would skew the average.
SUMS = """COUNT(*) requests, SUM(status='cancelled') cancelled,
  SUM(CASE WHEN cached IS NOT NULL THEN evaluated END) evaluated, SUM(cached) cached,
  SUM(CASE WHEN cached IS NULL THEN prompt END) unsplit,
  SUM(output) output, SUM(reasoning) reasoning, SUM(status='ok' AND output IS NULL) uncounted,
  SUM(CASE WHEN eval_ms IS NOT NULL THEN output END)*1000.0/SUM(eval_ms) tps,
  SUM(CASE WHEN prompt_ms IS NOT NULL THEN evaluated END)*1000.0/SUM(prompt_ms) prompt_tps,
  AVG(prompt_ms) prompt_ms, AVG(ended-started) duration, MAX(prompt) max_prompt"""

BUCKETS = [60, 300, 900, 1800, 3600, 10800, 21600, 86400, 604800]


def where(q, lo, hi):
    sql, args = 'ended>=? AND ended<?', [lo, hi]
    if q.get('model'):
        sql, args = sql + ' AND model=?', args + [q['model']]
    if q.get('status'):
        sql, args = sql + ' AND status=?', args + [q['status']]
    return sql, args


def window(db, q):
    now = time.time()
    hi = float(q.get('to') or now)
    lo = q.get('from')
    if not lo:
        lo = db.execute('SELECT MIN(started) FROM requests').fetchone()[0] or hi - 3600
    return min(float(lo), hi - 60), hi


def stats(db, q):
    lo, hi = window(db, q)
    bucket = next((b for b in BUCKETS if (hi - lo) / b <= 60), BUCKETS[-1])
    offset = time.localtime(hi).tm_gmtoff  # align buckets to local midnight
    w, args = where(q, lo, hi)
    totals = dict(db.execute('SELECT %s FROM requests WHERE %s' % (SUMS, w), args).fetchone())
    totals['busy'] = busy_seconds(db.execute(
        'SELECT started, ended FROM requests WHERE %s ORDER BY started' % w, args), lo, hi)
    slot = 'CAST((ended+%d)/%d AS INTEGER)' % (offset, bucket)
    series = [dict(r) for r in db.execute(
        'SELECT %s b, %s FROM requests WHERE %s GROUP BY b' % (slot, SUMS, w), args)]
    by_model = [dict(r) for r in db.execute(
        'SELECT %s b, model, COUNT(*) n FROM requests WHERE %s GROUP BY b, model' % (slot, w), args)]
    for r in series + by_model:
        r['t'] = r.pop('b') * bucket - offset
    models = [dict(r) for r in db.execute(
        'SELECT model, %s, MAX(ended) last_used FROM requests WHERE %s GROUP BY model' % (SUMS, w), args)]
    sql, a = 'started<? AND COALESCE(ended, ?)>?', [hi, hi, lo]
    if q.get('model'):
        sql, a = sql + ' AND model=?', a + [q['model']]
    loads = [dict(r) for r in db.execute('SELECT * FROM instances WHERE %s ORDER BY started' % sql, a)]
    # First-seen order, over all time: a model keeps its colour whatever the filter.
    known = [r[0] for r in db.execute(
        'SELECT model FROM (SELECT model, MIN(id) i FROM instances GROUP BY model '
        'UNION ALL SELECT model, 1000000+MIN(id) FROM requests GROUP BY model) GROUP BY model ORDER BY MIN(i)')]
    return {'from': lo, 'to': hi, 'bucket': bucket, 'offset': offset, 'totals': totals, 'series': series,
            'by_model': by_model, 'models': models, 'loads': loads, 'known_models': known}


SORTS = {'ended', 'prompt', 'cached', 'evaluated', 'output', 'duration', 'tps', 'messages'}


def requests(db, q):
    lo, hi = window(db, q)
    w, args = where(q, lo, hi)
    sort = q.get('sort') if q.get('sort') in SORTS else 'ended'
    order = 'ASC' if q.get('dir') == 'asc' else 'DESC'
    limit = min(200, max(1, int(q.get('limit') or 50)))
    offset = max(0, int(q.get('offset') or 0))
    rows = [dict(r) for r in db.execute(
        'SELECT *, ended-started duration, CASE WHEN eval_ms>0 THEN output*1000.0/eval_ms END tps '
        'FROM requests WHERE %s ORDER BY %s %s, id DESC LIMIT %d OFFSET %d' % (w, sort, order, limit, offset), args)]
    total = db.execute('SELECT COUNT(*) FROM requests WHERE ' + w, args).fetchone()[0]
    return {'rows': rows, 'total': total}


class Handler(http.server.BaseHTTPRequestHandler):
    collector = None
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        # Refuse other hostnames, so a web page can't reach us through DNS rebinding.
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0]
        if host not in ('localhost', '127.0.0.1'):
            return self.send(403, b'local only', 'text/plain')
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        try:
            if url.path == '/api/live':
                self.collector.last_view = time.time()
                return self.json(dict(self.collector.snapshot, api=self.collector.api, backup=self.collector.backup, now=time.time()))
            if url.path in ('/api/stats', '/api/requests'):
                db = ingest.connect(self.collector.db_path)
                try:
                    return self.json((stats if url.path == '/api/stats' else requests)(db, q))
                finally:
                    db.close()
        except ValueError as e:
            return self.json({'error': str(e)}, 400)
        except BrokenPipeError:
            return
        except Exception as e:
            traceback.print_exc()
            return self.json({'error': str(e)}, 500)
        name = {'/': 'index.html'}.get(url.path, url.path.lstrip('/'))
        if name not in os.listdir(STATIC):  # flat folder, so no path traversal
            return self.send(404, b'not found', 'text/plain')
        with open(os.path.join(STATIC, name), 'rb') as f:
            self.send(200, f.read(), mimetypes.guess_type(name)[0] or 'application/octet-stream')

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj).encode(), 'application/json')

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header('Content-Type', ctype + ('; charset=utf-8' if ctype.startswith('text') else ''))
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=8420)
    p.add_argument('--bind', default='127.0.0.1', help='only change this inside a container')
    p.add_argument('--db', default=os.path.join(ROOT, 'data', 'metrics.sqlite'))
    p.add_argument('--backups', default=os.path.join(ROOT, 'backups'))
    args = p.parse_args()
    home = lmstudio_home()
    if not os.path.isdir(os.path.join(home, 'server-logs')):
        sys.exit('No LM Studio server-logs folder in %s (set LMSTUDIO_HOME to override)' % home)
    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    db = ingest.connect(args.db)
    ingest.setup(db)
    db.close()
    # Bind the port before collecting, so a second copy exits instead of double-writing.
    server = http.server.ThreadingHTTPServer((args.bind, args.port), Handler)
    Handler.collector = Collector(args.db, home, args.backups)
    Handler.collector.start()
    print('LM Studio dashboard: http://localhost:%d' % args.port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
