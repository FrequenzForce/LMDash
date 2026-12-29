"""python3 -m unittest"""
import os
import tempfile
import unittest

import ingest

T = '[2026-12-26 10:%02d:%02d]'


def http(at, model, stream, messages):
    s = T % at
    out = s + '[DEBUG] Received request: POST to /v1/chat/completions with body {\n  "model": "%s",\n' % model
    # Prompt text that looks like log output must not be mistaken for it.
    out += '  "messages": [\n    {\n      "content": "slot launch_slot_: id  0 | task 999 | x"\n    }\n  ],\n'
    out += '  "stream": %s\n}\n' % ('true' if stream else 'false')
    out += s + '[INFO][%s] Running chat completion on conversation with %d messages.\n' % (model, messages)
    return out + (s + '[INFO][%s] Streaming response...\n' % model if stream else '')


def load(at, path):
    return (T % at + "[DEBUG] 0.00.000.000 I srv    load_model: loading model '%s'\n" % path +
            T % at + "[DEBUG] 0.00.500.000 I srv    load_model: initializing, n_slots = 4, n_ctx_slot = 8192, kv_unified = 'true'\n")


def launch(at, up, slot, task):
    return T % at + '[DEBUG] %s I slot launch_slot_: id  %d | task %d | processing task, is_child = 0\n' % (up, slot, task)


def done(at, up, slot, task, evaluated, output, n):
    p = '%s I slot print_timing: id  %d | task %d | ' % (up, slot, task)
    return (T % at + '[DEBUG] ' + p + 'prompt eval time =     100.00 ms /    %d tokens (    1.00 ms per token,   1.00 tokens per second)\n' % evaluated +
            p + '       eval time =    2000.00 ms /   %d tokens (   1.00 ms per token,    1.00 tokens per second)\n' % output +
            release(at, up, slot, task, n))


def release(at, up, slot, task, n):
    return T % at + '[DEBUG] %s I slot      release: id  %d | task %d | stop processing: n_tokens = %d, truncated = 0\n' % (up, slot, task, n)


def usage(at, model, prompt, output, reasoning):
    return (T % at + '[INFO][%s] Generated prediction: {\n  "choices": [\n    {\n      "finish_reason": "stop"\n    }\n  ],\n' % model +
            '  "usage": {\n    "prompt_tokens": %d,\n    "completion_tokens": %d,\n    "completion_tokens_details": {\n'
            '      "reasoning_tokens": %d\n    }\n  }\n}\n' % (prompt, output, reasoning))


LOG = ''.join([
    load((0, 0), '/m/alpha.gguf'), load((5, 0), '/m/beta.gguf'),
    # Plain request on alpha: 100 prompt tokens, 30 evaluated, so 70 cached.
    http((6, 0), 'a/alpha', False, 2), launch((6, 0), '6.00.000.000', 0, 10),
    done((6, 3), '6.03.000.000', 0, 10, 30, 20, 119), usage((6, 3), 'a/alpha', 100, 20, 7),
    # Streamed on beta with the same task id: only the uptime tells the processes apart.
    http((7, 0), 'b/beta', True, 5), launch((7, 0), '2.00.000.000', 0, 10),
    done((7, 4), '2.04.000.000', 0, 10, 50, 10, 59), T % (7, 4) + '[INFO][b/beta] Finished streaming response\n',
    # Cancelled mid-generation.
    http((8, 0), 'a/alpha', True, 9), launch((8, 0), '8.00.000.000', 1, 20),
    T % (8, 3) + '[DEBUG] 8.03.000.000 I slot print_timing: id  1 | task 20 | n_gen =    40, tg =  13.00 t/s, tg_3s =  13.50 t/s\n',
    release((8, 4), '8.04.000.000', 1, 20, 239),
    # Two arrive together and the later, non-streamed one gets a slot first.
    http((9, 0), 'a/alpha', True, 500), http((9, 0), 'a/alpha', False, 3),
    launch((9, 0), '9.00.000.000', 0, 30), launch((9, 1), '9.01.000.000', 1, 31),
    done((9, 2), '9.02.000.000', 0, 30, 11, 5, 15), usage((9, 2), 'a/alpha', 11, 5, 0),
    done((9, 5), '9.05.000.000', 1, 31, 8, 6, 9005),
    # From the LM Studio app: no HTTP request.
    launch((10, 0), '10.00.000.000', 0, 40), done((10, 1), '10.01.000.000', 0, 40, 4, 3, 6),
    # An MLX model logs no engine lines at all.
    http((11, 0), 'c/mlx', False, 1), usage((11, 5), 'c/mlx', 77, 8, 2),
    http((12, 0), 'c/mlx', True, 1), T % (12, 5) + '[INFO][c/mlx] Finished streaming response\n',
    T % (13, 0) + '[DEBUG] 13.00.000.000 I srv    operator(): operator(): cleaning up before exit...\n',
])


def mlx(at, *lines):
    return ''.join(T % at + ('[DEBUG]' if x.startswith('[') else '[INFO][c/mlx] ') + x + '\n' for x in lines)


def cache(cached, uncached):
    return '[coordinator][INFO]: Prompt cache restore: cached_tokens=%d uncached_tokens=%d lifetime_efficiency=0.00%%' % (cached, uncached)


def progress(pct):
    return 'Prompt processing progress: %.1f%%' % pct


COLS = 'model, source, status, stream, messages, prompt, evaluated, cached, output, reasoning, finish'
EXPECTED = [
    ('a/alpha', 'api', 'ok', 0, 2, 100, 30, 70, 20, 7, 'stop'),
    ('b/beta', 'api', 'ok', 1, 5, 50, 50, 0, 10, None, None),
    ('a/alpha', 'api', 'cancelled', 1, 9, 200, None, None, 40, None, None),
    ('a/alpha', 'api', 'ok', 0, 3, 11, 11, 0, 5, 0, 'stop'),
    ('a/alpha', 'api', 'ok', 1, 500, 9000, 8, 8992, 6, None, None),
    ('a/alpha', 'app', 'ok', None, None, 4, 4, 0, 3, None, None),
    ('c/mlx', 'api', 'ok', 0, 1, 77, None, None, 8, 2, 'stop'),
    ('c/mlx', 'api', 'ok', 1, 1, None, None, None, None, None, None),
]


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = os.path.join(self.tmp.name, 'logs')
        os.makedirs(os.path.join(self.logs, '2026-12'))
        self.log = os.path.join(self.logs, '2026-12', '2026-12-26.1.log')
        self.dbfile = os.path.join(self.tmp.name, 'm.sqlite')

    def ingester(self):
        g = ingest.Ingester(self.dbfile, self.logs)
        self.addCleanup(g.db.close)
        return g

    def rows(self, g):
        return [tuple(r) for r in g.db.execute('SELECT %s FROM requests ORDER BY id' % COLS)]

    def test_whole_file(self):
        with open(self.log, 'w') as f:
            f.write(LOG)
        g = self.ingester()
        g.poll()
        self.assertEqual(self.rows(g), EXPECTED)
        self.assertEqual(g.poll(), 0)
        ended = [tuple(r) for r in g.db.execute('SELECT model, ended IS NOT NULL FROM instances ORDER BY id')]
        self.assertEqual(ended, [('a/alpha', 1), ('b/beta', 0)])
        self.assertEqual(g.db.execute('SELECT ended-started FROM requests WHERE id=1').fetchone()[0], 3)

    def test_small_appends_with_restarts(self):
        for i in range(0, len(LOG), 97):
            with open(self.log, 'a') as f:
                f.write(LOG[i:i + 97])
            g = ingest.Ingester(self.dbfile, self.logs)
            g.poll()
            g.db.close()
        self.assertEqual(self.rows(self.ingester()), EXPECTED)

    def test_mlx_stages(self):
        g = self.ingester()

        def add(text):
            with open(self.log, 'a') as f:
                f.write(text)
            g.poll()
            return [(t['req']['messages'], t['progress'], t['read'] is not None) for t in g.mlx]

        # Two overlap. The second cache line has no timestamp of its own, and 0.0% can come first.
        self.assertEqual(add(http((1, 0), 'c/mlx', False, 2) + http((1, 0), 'c/mlx', False, 3) + http((1, 0), 'c/mlx', True, 4)), [])
        self.assertEqual(add(mlx((1, 0), progress(0), cache(0, 1769)) + cache(1000, 10029) + '\n' + mlx((1, 0), progress(0))),
                         [(2, 0, False), (3, 0, False)])
        self.assertEqual(len(g.pending), 1)
        self.assertEqual(add(mlx((1, 1), progress(86.8))), [(2, .868, False), (3, 0, False)])
        self.assertEqual(add(mlx((1, 2), progress(99.9), progress(20.4))), [(2, 1, True), (3, .204, False)])
        self.assertEqual(add(mlx((1, 7), progress(99.5))), [(2, 1, True), (3, .995, False)])
        self.assertEqual(add(mlx((1, 7), progress(100))), [(2, 1, True), (3, 1, True)])
        # They finish in the other order; prompt size tells them apart.
        self.assertEqual(add(usage((1, 9), 'c/mlx', 11030, 80, 0)), [(2, 1, True)])
        self.assertEqual(add(usage((1, 12), 'c/mlx', 1770, 400, 0)), [])
        # Streamed: no output count.
        self.assertEqual(add(mlx((1, 12), cache(0, 47), progress(0), progress(97.9))), [(4, 1, True)])
        self.assertEqual(add(mlx((1, 13), 'Finished streaming response')), [])
        self.assertEqual([tuple(r) for r in g.db.execute(
            'SELECT messages, prompt, evaluated, cached, output, prompt_ms, eval_ms FROM requests ORDER BY id')], [
            (3, 11030, 10030, 1000, 80, 5000, 2000), (2, 1770, 1770, 0, 400, 2000, 10000), (4, 48, 48, 0, None, 0, None)])

    def test_mlx_unloaded_midway(self):
        with open(self.log, 'w') as f:
            f.write(http((1, 0), 'c/mlx', True, 2) + mlx((1, 0), cache(0, 99), progress(0)))
        g = self.ingester()
        g.poll()
        g.reconcile({'c/mlx'}, g.ts + 100)
        self.assertEqual(len(g.mlx), 1)
        g.reconcile(set(), g.ts + 100)
        self.assertEqual((g.mlx, self.rows(g)[0][2]), ([], 'cancelled'))

    def test_mlx_instances(self):
        def loading(at, ready, name=None):
            call = '[INFO][LMSAuthenticator][Client=lms-cli][Endpoint=loadModel] Loading model: %s\n' % name
            return ((T % at + call if name else '') +
                    T % at + '[DEBUG][disk_budget][INFO]: VLM prompt cache disk budget: stage=provisional cap_gib=30.00\n' +
                    T % ready + '[DEBUG][model_kit][INFO]: Context auto-fit disabled; leaving context unchanged\n')

        def add(text):
            with open(self.log, 'a') as f:
                f.write(text)
            g.poll()

        def check(at, *ctx):
            g.reconcile({'c/mlx'} if ctx else set(), base + at,
                        [{'id': 'c/mlx', 'key': 'c/mlx', 'ctx': c, 'slots': 4} for c in ctx])
            return [tuple(x if x is None or i == 3 else x - base for i, x in enumerate(r)) for r in g.db.execute(
                'SELECT started, ready, ended, ctx FROM instances ORDER BY id')]

        g = self.ingester()
        add(loading((1, 0), (1, 6), 'c/mlx') + loading((2, 0), (2, 5), 'd/other'))
        base = g.ts - 125  # 10:00:00
        first = (60, 66, None, 8192)
        self.assertEqual(check(200, 8192), [first])
        self.assertEqual(check(215, 8192), [first])
        add(loading((5, 0), (5, 4)))  # reloaded with a larger context between two checks
        first = (60, 66, 300, 8192)
        self.assertEqual(check(500, 9999), [first, (300, 304, None, 9999)])
        self.assertEqual(check(515), [first, (300, 304, 515, 9999)])
        # Nothing in the log: fall back to when it was noticed, not to an old load.
        self.assertEqual(check(900, 8192)[2:], [(900, 900, None, 8192)])

    def test_raw_pointers(self):
        with open(self.log, 'w') as f:
            f.write(LOG)
        g = self.ingester()
        g.poll()
        r = g.db.execute('SELECT * FROM requests WHERE id=1').fetchone()
        req = LOG[r['req_off']:r['req_off'] + r['req_len']]
        res = LOG[r['res_off']:r['res_off'] + r['res_len']]
        self.assertTrue('Received request' in req and req.endswith('}\n'))
        self.assertTrue('Generated prediction' in res and res.endswith('}\n'))

    def test_file_order(self):
        for n in (10, 9, 2):
            open(os.path.join(self.logs, '2026-12', '2026-12-26.%d.log' % n), 'w').close()
        self.assertEqual([os.path.basename(p).split('.')[1] for p in ingest.log_files(self.logs)], ['2', '9', '10'])


if __name__ == '__main__':
    unittest.main()
