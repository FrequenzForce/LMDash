"""Turns LM Studio's server logs into rows in SQLite.

What the logs give us (GGUF / llama.cpp models):
  * "launch_slot_"          a task starts on a slot
  * "prompt eval time"      prompt tokens actually evaluated (i.e. NOT served from cache)
  * "eval time"             output tokens and generation time
  * "stop processing"       final context size, so:
        prompt = n_tokens - output + 1      cached = prompt - evaluated
  * "Generated prediction"  LM Studio's own usage block (non-streamed requests only)

Cancelled tasks print no timings, so their cached/evaluated split is stored as NULL.

MLX models log differently, and never say how many tokens have been generated so far:
  * "Prompt cache restore"        cached and uncached prompt tokens; prompt = their sum + 1
  * "Prompt processing progress"  0.0% when a request reaches the engine, then a percentage.
        It doesn't say which request, but prompts are read one at a time, in order.
  * "Generated prediction"        as above; "Finished streaming" for streamed requests
Their timings come from the log's clock, so they are only good to about a second.
Loading an MLX model is logged, mostly without its name, and unloading isn't logged at all,
so LM Studio's API says what is loaded and the log only supplies the load times.

Splash (LM Studio may pick it instead of MLX) numbers its requests, but doesn't name the model:
  * "Started · request 7"         input and cached tokens; the model's 0.0% line comes right after
  * "TTFT of request 7"           prompt finished; "own prefill" is the time spent reading it
  * "Done" / "Cancelled · request 7"   output tokens and exact speed, streamed or not
  * "Generated prediction"        as above, just before or just after "Done"
"""
import datetime
import glob
import json
import os
import re
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, offset INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS instances(
  id INTEGER PRIMARY KEY, path TEXT, model TEXT,  -- path is NULL for MLX models
  started REAL, ready REAL, ended REAL, ctx INTEGER, slots INTEGER);
CREATE TABLE IF NOT EXISTS requests(
  id INTEGER PRIMARY KEY, instance INTEGER, model TEXT,
  received REAL, started REAL, ended REAL NOT NULL,
  source TEXT,            -- 'api' or 'app' (no matching HTTP request)
  endpoint TEXT, stream INTEGER, messages INTEGER,
  status TEXT,            -- 'ok' or 'cancelled'
  prompt INTEGER, evaluated INTEGER, cached INTEGER, output INTEGER, reasoning INTEGER,
  prompt_ms REAL, eval_ms REAL, finish TEXT,
  engine TEXT,            -- 'llama.cpp', 'mlx' or 'splash'
  file TEXT, req_off INTEGER, req_len INTEGER,        -- where the raw request lives
  res_file TEXT, res_off INTEGER, res_len INTEGER);   -- and the raw response
CREATE INDEX IF NOT EXISTS req_ended ON requests(ended);
CREATE INDEX IF NOT EXISTS req_instance ON requests(instance);
"""

HEAD = re.compile(rb'^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]\[([A-Z]+)\]')
UPTIME = re.compile(r'^(\d+)\.(\d\d)\.(\d{3})\.(\d{3}) ')
TAGGED = re.compile(r'^\[([^\]]+)\] (.*)')
LAUNCH = re.compile(r'launch_slot_: id +(\d+) \| task (\d+)')
PROMPT = re.compile(r'task (\d+) \| prompt eval time = +([\d.]+) ms / +(\d+) tokens')
EVAL = re.compile(r'task (\d+) \| +eval time = +([\d.]+) ms / +(\d+) tokens')
RELEASE = re.compile(r'task (\d+) \| stop processing: n_tokens = (\d+)')
GEN = re.compile(r'task (\d+) \| n_gen = +(\d+), tg = +([\d.]+) t/s(?:, tg_3s = +([\d.]+))?')
PROGRESS = re.compile(r'task (\d+) \| prompt processing, n_tokens = +(\d+), progress = +([\d.]+)')
MLX_CACHE = re.compile(r'^\[coordinator\]\[\w+\]: Prompt cache restore: cached_tokens=(\d+) uncached_tokens=(\d+)')
MLX_PROGRESS = re.compile(r'^Prompt processing progress: ([\d.]+)%')
MLX_LOAD = re.compile(rb'\[disk_budget\]\[INFO\]: .*stage=provisional')
MLX_READY = re.compile(rb'\[model_kit\]\[INFO\]: ')
LOAD_CALL = re.compile(rb'\[Endpoint=loadModel\] Loading model: (\S+)')
SPLASH = re.compile(r'^\d\d:\d\d:\d\d (\w+) · request (\d+) · input ([\d,]+) · cached ([\d,]+)(.*)')
SPLASH_READ = re.compile(r'^\d\d:\d\d:\d\d TTFT of request (\d+): [\d.]+ ms: own prefill ([\d.]+)')
SPLASH_OUTPUT = re.compile(r' · output ([\d,]+)')
SPLASH_TPS = re.compile(r' · ([\d.,]+) tok/s')
LOADING = re.compile(r"load_model: loading model '(.+)'")
INIT = re.compile(r'load_model: initializing, n_slots = (\d+), n_ctx_slot = (\d+)')
USAGE = re.compile(rb'^\s+"(prompt_tokens|completion_tokens|reasoning_tokens)": (\d+)')
FINISH = re.compile(rb'^\s+"finish_reason": "(\w+)"')
TOP_MODEL = re.compile(rb'^  "model": "([^"]+)"')
INFERENCE = re.compile(r'(completions|responses|embeddings|messages|/chat)$')

PENDING_TTL = 1800  # forget requests that never reached the engine


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA temp_store=MEMORY')  # the container has no writable temp folder for big sorts
    return db


def setup(db):
    """Create the tables, and bring a database from before `engine` existed up to date."""
    db.executescript(SCHEMA)
    if 'engine' not in [r['name'] for r in db.execute('PRAGMA table_info(requests)')]:
        db.execute('ALTER TABLE requests ADD COLUMN engine TEXT')
        db.execute("UPDATE requests SET engine=CASE WHEN instance IS NULL THEN 'mlx' ELSE 'llama.cpp' END")
        db.commit()


def count(text):
    return int(text.replace(',', ''))


def log_files(log_dir):
    """Log files oldest first. '.10.log' must come after '.9.log'."""
    def key(p):
        name = os.path.basename(p)
        return [int(n) for n in re.findall(r'\d+', name)] or [0], name
    return sorted(glob.glob(os.path.join(log_dir, '*', '*.log')), key=key)


def file_size(path, growing):
    """Docker Desktop's file sharing caches stat() indefinitely; opening the file refreshes it."""
    if not growing:
        return os.path.getsize(path)
    with open(path, 'rb') as f:
        return os.fstat(f.fileno()).st_size


class Ingester:
    def __init__(self, db_path, log_dir):
        self.log_dir = log_dir
        self.db = connect(db_path)
        setup(self.db)
        self._ts_cache = (None, 0.0)
        self.file = None
        self.load_state()

    # ---- state survives restarts, and is committed together with file offsets ----
    def load_state(self):
        row = self.db.execute("SELECT v FROM kv WHERE k='state'").fetchone()
        s = json.loads(row['v']) if row else {}
        self.ts = s.get('ts', 0.0)
        self.live = s.get('live', [])          # running engine processes
        self.tasks = s.get('tasks', {})        # "instance:task" -> open task
        self.mlx = s.get('mlx', [])            # open MLX requests, in the order they started
        self.restores = s.get('restores', [])  # MLX cache lines whose request hasn't started yet
        self.splash = s.get('splash', [])      # open Splash requests, in the order they started
        self.splash_models = s.get('splash_models', [])  # models last seen running on Splash
        self.early = s.get('early', [])        # Splash usage blocks logged before their "Done" line
        self.pending = s.get('pending', [])    # HTTP requests not yet on a slot
        self.recent = s.get('recent', [])      # finished, may still get a usage block
        self.paths = s.get('paths', {})        # model file -> LM Studio model id
        self.mode = s.get('mode')              # None | 'body' | 'pred'
        self.pred = s.get('pred')

    def save_state(self):
        keys = ('ts', 'live', 'tasks', 'mlx', 'restores', 'splash', 'splash_models', 'early',
                'pending', 'recent', 'paths', 'mode', 'pred')
        blob = json.dumps({k: getattr(self, k) for k in keys})
        self.db.execute("INSERT OR REPLACE INTO kv VALUES('state', ?)", (blob,))

    def poll(self, on_file=None):
        """Read everything appended since last time. Returns bytes consumed."""
        offsets = {r['path']: r['offset'] for r in self.db.execute('SELECT * FROM files')}
        total = 0
        paths = log_files(self.log_dir)
        for i, path in enumerate(paths):
            rel = os.path.relpath(path, self.log_dir)
            try:
                size = file_size(path, growing=i >= len(paths) - 3)
            except OSError:
                continue
            start = offsets.get(rel, 0)
            if size <= start:
                continue
            if on_file:
                on_file(rel)
            try:
                end = self.read(path, rel, start)
                self.db.execute('INSERT OR REPLACE INTO files VALUES(?,?)', (rel, end))
                self.save_state()
                self.db.commit()
            except Exception:
                self.db.rollback()
                self.load_state()
                raise
            total += end - start
        return total

    def read(self, path, rel, pos):
        self.file = rel
        with open(path, 'rb') as f:
            f.seek(pos)
            for raw in f:
                if not raw.endswith(b'\n'):
                    break  # half-written line, pick it up next time
                self.line(raw, pos)
                pos += len(raw)
        return pos

    # ---- line dispatch ----
    def line(self, raw, off):
        m = HEAD.match(raw) if raw[:1] == b'[' else None
        if m:
            if self.mode == 'body' and self.pending and self.pending[-1]['file'] == self.file:
                self.pending[-1]['len'] = off - self.pending[-1]['off']
            self.mode = None
            if m[1] != self._ts_cache[0]:
                t = datetime.datetime.strptime(m[1].decode(), '%Y-%m-%d %H:%M:%S')
                self._ts_cache = (m[1], t.timestamp())
            self.ts = self._ts_cache[1]
            text = raw[m.end():].decode('utf-8', 'replace').strip()
            tagged = TAGGED.match(text)
            if tagged:
                self.model_line(tagged[1], tagged[2], off)
            elif text.startswith('Received request: POST to '):
                self.received(text.split(' ')[4], off)
            elif MLX_CACHE.match(text):
                self.mlx_cache(text)
            elif m[2] == b'DEBUG' and not self.splash_line(text):
                self.engine(text)
        elif self.mode == 'body':
            req = self.pending[-1]
            # Top-level keys only: prompt text is always nested deeper.
            if raw.startswith(b'  "model"'):
                t = TOP_MODEL.match(raw)
                req['model'] = t[1].decode() if t else None
            elif raw.startswith(b'  "stream": true'):
                req['stream'] = 1
        elif self.mode == 'pred':
            self.pred_line(raw, off)
        elif raw[:1].isdigit():
            text = raw.decode('utf-8', 'replace').strip()
            if not self.splash_line(text) and UPTIME.match(text):
                self.engine(text)
        elif raw.startswith(b'[coordinator]'):  # second line of one log entry
            self.mlx_cache(raw.decode('utf-8', 'replace').strip())

    # ---- HTTP side ----
    def received(self, endpoint, off):
        if not INFERENCE.search(endpoint):
            return
        self.pending = [p for p in self.pending if self.ts - p['ts'] < PENDING_TTL]
        self.pending.append({'ts': self.ts, 'endpoint': endpoint, 'model': None, 'stream': 0,
                             'messages': None, 'file': self.file, 'off': off, 'len': None})
        self.mode = 'body'

    def model_line(self, model, text, off):
        if text.startswith('Running chat completion'):
            n = re.search(r'with (\d+) messages', text)
            for p in reversed(self.pending):
                if p['messages'] is None:
                    p['model'], p['messages'] = model, int(n[1]) if n else None
                    break
        elif text.startswith('Streaming response'):
            for p in reversed(self.pending):
                if p['model'] == model:
                    p['stream'] = 1
                    break
        elif MLX_PROGRESS.match(text):
            self.mlx_progress(model, float(MLX_PROGRESS.match(text)[1]))
        elif text.startswith('Generated prediction'):
            self.mode = 'pred'
            self.pred = {'model': model, 'file': self.file, 'off': off}
        elif text.startswith('Finished streaming'):
            # llama.cpp requests are recorded on slot release. For MLX this is the only
            # closing line, and it doesn't give the number of output tokens.
            if model in self.splash_models:
                return  # recorded from its "Done" line
            if not any(i['model'] == model for i in self.live):
                t = self.mlx_take(model, stream=1)
                if t:
                    self.mlx_close(t, 'ok')
                    return
                p = self.take_pending(model, stream=1)
                if p:
                    self.insert(model=model, req=p, started=p['ts'], status='ok')

    def pred_line(self, raw, off):
        m = USAGE.match(raw)
        if m:
            self.pred[m[1].decode()] = int(m[2])
            return
        m = FINISH.match(raw)
        if m:
            self.pred['finish'] = m[1].decode()
        elif raw.rstrip() == b'}':
            self.pred['len'] = off + len(raw) - self.pred['off']
            self.mode = None
            self.finish_prediction(self.pred)
            self.pred = None

    def finish_prediction(self, p):
        out, prompt = p.get('completion_tokens'), p.get('prompt_tokens')
        same = [r for r in self.recent if r['model'] == p['model']]
        hit = next((r for r in reversed(same) if r['output'] == out and r['prompt'] == prompt), None)
        hit = hit or next((r for r in reversed(same) if out and r['output'] == out), None)
        if hit:
            self.recent.remove(hit)
            rid = hit['id']
            if hit['req'] and hit['req']['stream']:
                self.swap_request(hit)
        else:
            if p['model'] in self.splash_models:
                self.early = [e for e in self.early if self.ts - e['ts'] < 60] + [dict(p, ts=self.ts)]
                return
            if any(i['model'] == p['model'] for i in self.live):
                return  # llama.cpp owns this one; it is recorded from the slot
            t = self.mlx_take(p['model'], stream=0, prompt=prompt)
            if t:
                rid = self.mlx_close(t, 'ok', prompt, out)
            else:
                req = self.take_pending(p['model'], stream=0)
                rid = self.insert(model=p['model'], req=req, started=req['ts'] if req else self.ts,
                                  status='ok', prompt=prompt, output=out)
        self.add_usage(rid, p)

    def add_usage(self, rid, p):
        self.db.execute('UPDATE requests SET reasoning=?, finish=?, res_file=?, res_off=?, res_len=? WHERE id=?',
                        (p.get('reasoning_tokens'), p.get('finish'), p['file'], p['off'], p['len'], rid))

    def swap_request(self, hit):
        """Only non-streamed requests get a usage block, so `hit` was paired with the wrong
        HTTP request: two arrived together and the later one reached a slot first.
        Trade with the neighbour that holds a non-streamed request."""
        def fits(x):
            return x['req'] and not x['req']['stream'] and x['req']['model'] == hit['model'] \
                and x['req']['ts'] <= hit['ts'] + 1 and hit['req']['ts'] <= x['ts'] + 1
        other = [t for t in list(self.tasks.values()) + self.splash if fits(t)] + [r for r in self.recent if fits(r)]
        if not other:
            return
        o = min(other, key=lambda x: abs(x['req']['ts'] - hit['req']['ts']))
        o['req'], hit['req'] = hit['req'], o['req']
        for x in (o, hit):
            if 'id' in x:
                r = x['req']
                self.db.execute('UPDATE requests SET received=?, endpoint=?, stream=?, messages=?, file=?, '
                                'req_off=?, req_len=? WHERE id=?',
                                (r['ts'], r['endpoint'], r['stream'], r['messages'], r['file'],
                                 r['off'], r['len'], x['id']))

    def take_pending(self, model, stream=None):
        for i, p in enumerate(self.pending):
            if p['model'] == model and (stream is None or p['stream'] == stream):
                return self.pending.pop(i)
        return None

    # ---- MLX engine ----
    def mlx_cache(self, text):
        m = MLX_CACHE.match(text)
        if not m:
            return
        split = {'cached': int(m[1]), 'evaluated': int(m[2])}
        # Usually logged just before the request's 0.0% line, sometimes just after.
        t = next((t for t in self.mlx if t['evaluated'] is None), None)
        if t:
            t.update(split)
        else:
            self.restores = [r for r in self.restores if self.ts - r['ts'] < 60] + [dict(split, ts=self.ts)]

    def mlx_progress(self, model, pct):
        if any(i['model'] == model for i in self.live):
            return  # llama.cpp logs these too, but its slot lines say more
        if self.splash_progress(model, pct):
            return
        if pct == 0:
            if not self.restores and any(not i['model'] for i in self.live):
                return  # may be a llama.cpp model whose id we haven't learned yet
            req = self.take_pending(model)
            if req:
                r = self.restores.pop(0) if self.restores else {}
                self.mlx.append({'model': model, 'req': req, 'ts': self.ts, 'progress': 0, 'read_from': None,
                                 'read': None, 'cached': r.get('cached'), 'evaluated': r.get('evaluated')})
            return
        reading = [t for t in self.mlx if t['model'] == model and t['read'] is None]
        if len(reading) > 1 and pct / 100 < reading[0]['progress']:
            self.mlx_read(reading.pop(0))  # went backwards: this is the next prompt
        if not reading:
            return
        t = reading[0]
        t['progress'] = pct / 100
        # The last prompt token belongs to generation, so reading tops out at (n-1)/n.
        n = t['evaluated']
        if pct >= 100 or n and pct + .051 >= 100 * (n - 1) / n:
            self.mlx_read(t)

    def mlx_read(self, t):
        """Prompt finished; the next one in line starts being read now."""
        t.update(read=self.ts, progress=1)
        for other in self.mlx:
            if other['model'] == t['model'] and other['read'] is None:
                other['read_from'] = self.ts

    def mlx_take(self, model, stream, prompt=None):
        mine = [t for t in self.mlx if t['model'] == model]
        if not mine:
            return None
        def rank(t):  # ties go to the oldest
            size = t['evaluated'] is not None and t['cached'] + t['evaluated'] + 1 == prompt
            return (not size, t['req']['stream'] != stream, t['read'] is None)
        t = min(mine, key=rank)
        if t['req']['stream'] != stream:
            if rank(t)[0]:
                return None  # neither its size nor its kind fits: not one we saw start
            other = next((o for o in mine if o['req']['stream'] == stream), None)
            if other:
                t['req'], other['req'] = other['req'], t['req']
        return t

    def mlx_close(self, t, status, prompt=None, output=None):
        self.mlx.remove(t)
        cached, ev = t['cached'], t['evaluated']
        if ev is not None:
            if prompt is None:
                prompt = cached + ev + 1
            if cached + ev + 1 == prompt:
                ev += 1
            else:
                cached = ev = None  # paired with another request's cache line
        prompt_ms = eval_ms = None
        if t['read'] is not None:
            if ev is not None:
                prompt_ms = 1000 * (t['read'] - (t['read_from'] or t['ts']))
            if output is not None:
                eval_ms = 1000 * (self.ts - t['read'])
        return self.insert(model=t['model'], req=t['req'], started=t['ts'], status=status, prompt=prompt,
                           evaluated=ev, cached=cached, output=output, prompt_ms=prompt_ms, eval_ms=eval_ms)

    # ---- Splash engine ----
    def splash_line(self, text):
        """True if this was one of Splash's request lines."""
        m = SPLASH_READ.match(text)
        if m:
            t = next((t for t in reversed(self.splash) if t['id'] == int(m[1]) and t['read'] is None), None)
            if t:
                t.update(read=self.ts, progress=1, prompt_ms=float(m[2]))
            return True
        m = SPLASH.match(text)
        if not m:
            return False
        rid, prompt, cached = int(m[2]), count(m[3]), count(m[4])
        out = SPLASH_OUTPUT.search(m[5])
        if m[1] == 'Started':
            t = {'id': rid, 'model': None, 'req': None, 'ts': self.ts, 'progress': 0, 'read': None,
                 'prompt': prompt, 'cached': cached, 'prompt_ms': None}
            self.splash.append(t)
            model = next((p['model'] for p in self.pending if p['model'] in self.splash_models), None)
            if model:
                self.splash_attach(t, model)
        elif out:
            speed = SPLASH_TPS.search(m[5])
            self.splash_close(rid, prompt, cached, 'ok' if m[1] == 'Done' else 'cancelled',
                              count(out[1]), float(speed[1].replace(',', '')) if speed else None)
        return True

    def splash_attach(self, t, model):
        """Now we know whose request this is. Request numbers restart when the engine does."""
        for old in [o for o in self.splash if o is not t and o['model'] == model and o['id'] == t['id']]:
            self.splash_close(old['id'], old['prompt'], old['cached'], 'cancelled')
        t.update(model=model, req=self.take_pending(model))
        if model not in self.splash_models:
            self.splash_models.append(model)

    def splash_progress(self, model, pct):
        """True if this progress line came from Splash, not MLX."""
        known = model in self.splash_models
        if pct == 0:
            if self.restores and not known:
                return False
            t = next((t for t in self.splash if t['model'] is None), None)
            if t:
                self.splash_attach(t, model)
            elif known and self.restores:  # only MLX logs cache restores: it was reloaded there
                self.splash_models.remove(model)
                return False
            return bool(t) or known
        t = next((t for t in self.splash if t['model'] == model and t['read'] is None), None)
        if t:
            t['progress'] = pct / 100
        return known

    def splash_close(self, rid, prompt, cached, status, output=None, tps=None):
        t = next((t for t in self.splash if (t['id'], t['prompt'], t['cached']) == (rid, prompt, cached)), None)
        if t:
            self.splash.remove(t)
        else:  # started before we were watching
            t = {'model': None, 'req': None, 'ts': self.ts, 'prompt_ms': None}
        model = t['model'] or (self.splash_models[0] if len(self.splash_models) == 1 else 'unknown')
        row = self.insert(model=model, req=t['req'], engine='splash', started=t['ts'], status=status, prompt=prompt,
                          evaluated=prompt - cached, cached=cached, output=output, prompt_ms=t['prompt_ms'],
                          eval_ms=1000 * output / tps if output and tps else None)
        # A cancelled request's usage block has no token counts.
        want = (prompt, output) if status == 'ok' else (None, None)
        hit = {'id': row, 'model': model, 'output': output, 'prompt': prompt, 'req': t['req'], 'ts': t['ts']}
        p = next((e for e in self.early if e['model'] == model and
                  (e.get('prompt_tokens'), e.get('completion_tokens')) in (want, (prompt, output))), None)
        if p:
            self.early.remove(p)
            self.add_usage(row, p)
            if t['req'] and t['req']['stream']:
                self.swap_request(hit)
        elif status == 'ok':
            self.recent = (self.recent + [hit])[-16:]

    # ---- engine side ----
    def engine(self, text):
        m = UPTIME.match(text)
        up = int(m[1]) * 60 + int(m[2]) + int(m[3]) / 1e3 + int(m[4]) / 1e6 if m else None

        m = LOADING.search(text)
        if m:
            return self.loading(m[1], up or 0)
        inst = self.find_instance(up)
        m = INIT.search(text)
        if m and inst:
            inst['ready'] = self.ts
            self.db.execute('UPDATE instances SET ready=?, slots=?, ctx=? WHERE id=?',
                            (self.ts, int(m[1]), int(m[2]), inst['id']))
            return
        if 'cleaning up before exit' in text and inst:
            return self.end_instance(inst, self.ts)
        m = LAUNCH.search(text)
        if m:
            return self.launch(inst, m[1], m[2], up)

        m = GEN.search(text)
        if m:
            t = self.task(inst, m[1])
            if t:
                t.update(gen=int(m[2]), tps=float(m[4] or m[3]), progress=1)
            return
        m = PROGRESS.search(text)
        if m:
            t = self.task(inst, m[1])
            if t:
                t.update(seen=int(m[2]), progress=float(m[3]))
            return
        m = PROMPT.search(text)
        if m:
            t = self.task(inst, m[1])
            if t:
                t.update(prompt_ms=float(m[2]), evaluated=int(m[3]))
            return
        m = EVAL.search(text)
        if m:
            t = self.task(inst, m[1])
            if t:
                t.update(eval_ms=float(m[2]), output=int(m[3]))
            return
        m = RELEASE.search(text)
        if m:
            t = self.task(inst, m[1])
            if t:
                t['n'] = int(m[2])
                self.close_task(t, up)

    def find_instance(self, up):
        """Engine lines don't name their model, but (time - uptime) identifies the process."""
        if not self.live:
            return None
        if up is None or len(self.live) == 1:
            return self.live[-1] if len(self.live) == 1 else None
        inst = min(self.live, key=lambda i: abs(self.ts - up - i['born']))
        inst['born'] = self.ts - up  # follow slow clock drift
        return inst

    def loading(self, path, up):
        for old in [i for i in self.live if i['path'] == path and not i['ready']]:
            self.end_instance(old, self.ts)  # that load never completed
        model = self.paths.get(path)
        cur = self.db.execute('INSERT INTO instances(path, model, started) VALUES(?,?,?)',
                              (path, model or os.path.basename(path), self.ts - up))
        self.live.append({'id': cur.lastrowid, 'path': path, 'model': model,
                          'born': self.ts - up, 'ready': None})

    def end_instance(self, inst, ts):
        for t in [t for t in self.tasks.values() if t['inst'] == inst['id']]:
            self.close_task(t, None)
        self.db.execute('UPDATE instances SET ended=? WHERE id=?', (ts, inst['id']))
        self.live.remove(inst)

    def launch(self, inst, slot, task, up):
        iid = inst['id'] if inst else None
        for t in [t for t in self.tasks.values() if t['inst'] == iid and t['slot'] == int(slot)]:
            self.close_task(t, up)  # its release line was lost
        req = None
        if inst and inst['model']:
            req = self.take_pending(inst['model'])
        elif self.pending:
            taken = {i['model'] for i in self.live if i['model']}
            req = next((p for p in self.pending if p['model'] and p['model'] not in taken), None)
            if req:
                self.pending.remove(req)
                if inst:
                    self.learn(inst, req['model'])
        self.tasks['%s:%s' % (iid, task)] = {
            'inst': iid, 'task': task, 'slot': int(slot), 'up': up, 'ts': self.ts, 'req': req}

    def learn(self, inst, model):
        """First API request on a model file tells us its LM Studio id; relabel older rows."""
        path = inst['path']
        self.paths[path] = model
        for i in self.live:
            if i['path'] == path:
                i['model'] = model
        self.db.execute('UPDATE instances SET model=? WHERE path=?', (model, path))
        self.db.execute('UPDATE requests SET model=? WHERE instance IN '
                        '(SELECT id FROM instances WHERE path=?)', (model, path))

    def task(self, inst, task):
        if inst:
            t = self.tasks.get('%s:%s' % (inst['id'], task))
            if t:
                return t
        return next((t for t in self.tasks.values() if t['task'] == task), None)

    def close_task(self, t, up):
        self.tasks.pop('%s:%s' % (t['inst'], t['task']), None)
        inst = next((i for i in self.live if i['id'] == t['inst']), None)
        model = (inst and (inst['model'] or os.path.basename(inst['path']))) or \
                (t['req'] and t['req']['model']) or 'unknown'
        dur = up - t['up'] if up is not None and t['up'] is not None and up >= t['up'] else self.ts - t['ts']
        n, out, ev = t.get('n'), t.get('output'), t.get('evaluated')
        if out is not None and ev is not None:
            status = 'ok'
            prompt = n - out + 1 if n is not None else None
            cached = max(0, prompt - ev) if prompt is not None else None
        else:
            # Cancelled. Output is the last progress tick, so slightly low.
            status, cached, ev = 'cancelled', None, None
            out = t.get('gen', 0)
            prompt = max(0, n - max(0, out - 1)) if n is not None else None
        rid = self.insert(model=model, req=t['req'], instance=t['inst'], engine='llama.cpp', started=self.ts - dur, status=status,
                          prompt=prompt, evaluated=ev, cached=cached, output=out,
                          prompt_ms=t.get('prompt_ms'), eval_ms=t.get('eval_ms'))
        if status == 'ok':
            self.recent = (self.recent + [{'id': rid, 'model': model, 'output': out, 'prompt': prompt,
                                           'req': t['req'], 'ts': t['ts']}])[-16:]

    def insert(self, model, req, started, status, instance=None, engine='mlx', **tok):
        row = dict(tok, model=model, instance=instance, engine=engine, started=started, ended=self.ts, status=status,
                   source='api' if req else 'app')
        if req:
            row.update(received=req['ts'], endpoint=req['endpoint'], stream=req['stream'],
                       messages=req['messages'], file=req['file'], req_off=req['off'], req_len=req['len'])
        cols = list(row)
        cur = self.db.execute('INSERT INTO requests(%s) VALUES(%s)' % (','.join(cols), ','.join('?' * len(cols))),
                              [row[c] for c in cols])
        return cur.lastrowid

    def reconcile(self, loaded_ids, now, mlx=(), splash=None):
        """LM Studio says what is loaded; close processes that died without a goodbye.
        `mlx` has the Splash instances too, and `splash` their ids (None if it doesn't say)."""
        if splash is not None:
            self.splash_models = sorted(splash)
            self.mlx = [t for t in self.mlx if t['model'] not in splash]
        for t in [t for t in self.splash if t['model'] not in loaded_ids and now - t['ts'] > 60]:
            self.splash_close(t['id'], t['prompt'], t['cached'], 'cancelled')
        stale = [i for i in self.live if i['model'] and i['ready'] and i['model'] not in loaded_ids
                 and now - i['ready'] > 60]
        for inst in stale:
            self.end_instance(inst, max(self.ts, inst['ready']))
        gone = [t for t in self.mlx if t['model'] not in loaded_ids and now - t['ts'] > 60]
        for t in gone:
            self.mlx_close(t, 'cancelled')
        self.mlx_instances(mlx, now)
        self.save_state()
        self.db.commit()

    def mlx_instances(self, loaded, now):
        """Keep `instances` in step with the MLX models the API lists: [{id, key, ctx, slots}]."""
        row = self.db.execute("SELECT v FROM kv WHERE k='api_seen'").fetchone()
        since = float(row['v']) if row else 0
        have = {}
        for r in self.db.execute('SELECT * FROM instances WHERE path IS NULL AND ended IS NULL').fetchall():
            m = next((m for m in loaded if m['id'] == r['model']), None)
            if m and m['ctx'] == r['ctx'] and m['slots'] == r['slots']:
                have[r['model']] = r
            else:  # unloaded, or reloaded with other settings, some time since the last check
                self.db.execute('UPDATE instances SET ended=? WHERE id=?', (now, r['id']))
        for m in loaded:
            if m['id'] in have:
                continue
            started, ready = self.mlx_load_times(m, since) or (now, now)
            self.db.execute('UPDATE instances SET ended=MAX(started, ?) WHERE path IS NULL AND model=? AND ended=?',
                            (started, m['id'], now))
            self.db.execute('INSERT INTO instances(model, started, ready, ctx, slots) VALUES(?,?,?,?,?)',
                            (m['id'], started, ready or now, m['ctx'], m['slots']))
        self.db.execute("INSERT OR REPLACE INTO kv VALUES('api_seen', ?)", (str(now),))

    def mlx_load_times(self, m, since):
        """(started, ready) of the latest MLX load since the last check that can be this model's."""
        taken = {r[0] for r in self.db.execute('SELECT ready FROM instances WHERE path IS NULL')}
        loads, call = [], None
        since -= 120  # a load that was under way at the last check
        paths = log_files(self.log_dir)
        for i, path in enumerate(paths):
            if i < len(paths) - 3 and os.path.getmtime(path) < since:
                continue
            with open(path, 'rb') as f:
                for raw in f:
                    if raw[:1] != b'[' or not (MLX_LOAD.search(raw) or MLX_READY.search(raw) or LOAD_CALL.search(raw)):
                        continue
                    h = HEAD.match(raw)
                    if not h:
                        continue
                    ts = datetime.datetime.strptime(h[1].decode(), '%Y-%m-%d %H:%M:%S').timestamp()
                    named = LOAD_CALL.search(raw)
                    if named:
                        call = (ts, named[1].decode())
                    elif MLX_LOAD.search(raw):
                        mine = call if call and ts - call[0] < 60 else None
                        loads.append([mine[0] if mine else ts, None, mine and mine[1]])
                        call = None
                    elif loads and loads[-1][1] is None:
                        loads[-1][1] = ts
        for started, ready, name in reversed(loads):
            if started >= since and ready not in taken and name in (None, m['key'], m['id']):
                return started, ready
        return None
