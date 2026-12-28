"""Image smoke tests for the optional tracing bootstrap.

Run with RUN_IMAGE_SMOKE=1. Builds uniquely named local images with --pull=false
(python:3.12-alpine must already be cached), starts disposable containers on a
private internal network without publishing ports, and removes only its own
resources, also on Ctrl-C or SIGTERM. All telemetry is synthetic and goes to a fake sink.
"""
import atexit
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'minimal_django'
RUN = f'infra-t11-{uuid.uuid4().hex[:10]}'
LABELS = ('off', 'web', 'celery', 'prop', 'kill', 'down', 'gone', 'hang', 'fork', 'lean', 'gevent')
CLIENT = ['python', '/usr/src/app/client.py']
SECURITY = ['--memory', '256m', '--cpus', '1', '--pids-limit', '256',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']
# Values that must never appear in exported names, scopes, or attribute keys and values.
FORBIDDEN = ('712409', 'synthetic-query', 'synthetic-header', 'user_id', 'X-Test', 'synthetic=caller')
SERVICE = 'fixture-app.example.test'
REQUEST, TASK, CALL = 'GET /items/{pk}/', 'celery core.celery.fetch_dependency', 'GET <sink>'
CALLER_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
CALLER_SPAN_ID = 'b7ad6b7169203331'
containers, images, networks = [], [], []
_old_sigterm = None


def docker(*args, check=True, timeout=300, env=None, input=None):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout,
                            env=env, input=input)
    if check and result.returncode:
        # Command output may echo environment; show only the docker verb and status.
        raise RuntimeError(f'docker {args[0]} failed with status {result.returncode}')
    return result.stdout.strip()


def exists(kind, name):
    return subprocess.run(['docker', kind, 'inspect', name], capture_output=True).returncode == 0


def cleanup():
    """Remove only this run's resources; safe to call repeatedly."""
    while containers:
        subprocess.run(['docker', 'rm', '-f', '-v', containers.pop()], capture_output=True)
    while networks:
        subprocess.run(['docker', 'network', 'rm', networks.pop()], capture_output=True)
    while images:
        subprocess.run(['docker', 'image', 'rm', images.pop()], capture_output=True)


def setUpModule():
    global _old_sigterm
    if os.environ.get('RUN_IMAGE_SMOKE') != '1':
        raise unittest.SkipTest('set RUN_IMAGE_SMOKE=1 to build and run the image smoke tests')
    if not exists('image', 'python:3.12-alpine'):
        raise RuntimeError('python:3.12-alpine is not cached; pull it once before running with --pull=false')
    names = [(kind, name) for kind in ('image', 'container', 'network')
             for name in (f'{RUN}-base', f'{RUN}-app', f'{RUN}-net',
                          *(f'{RUN}-{label}-{role}' for label in LABELS for role in ('sink', 'app')))]
    if any(exists(kind, name) for kind, name in names):
        raise RuntimeError('unique smoke resource name already exists')
    # Ctrl-C raises KeyboardInterrupt past tearDownModule; SIGTERM would skip it entirely.
    atexit.register(cleanup)
    _old_sigterm = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    images.append(f'{RUN}-base')
    docker('build', '--pull=false', '-t', f'{RUN}-base', '-f', str(ROOT / 'Dockerfile'), str(ROOT), timeout=900)
    images.append(f'{RUN}-app')
    docker('build', '--pull=false', '-t', f'{RUN}-app', '-f', '-', str(FIXTURE),
           input=f'FROM {RUN}-base\nCOPY --chown=django . /usr/src/app\n')
    networks.append(f'{RUN}-net')
    docker('network', 'create', '--internal', f'{RUN}-net')


def tearDownModule():
    cleanup()
    if _old_sigterm is not None:
        signal.signal(signal.SIGTERM, _old_sigterm)


class Stack:
    """A sink plus one app container; the caller chooses the container command and env."""

    def __init__(self, label):
        self.label = label
        self.sink = f'{RUN}-{label}-sink'
        self.app = f'{RUN}-{label}-app'
        # Aliases are unique per stack: they share one internal network.
        self.sink_alias, self.app_alias = f'{label}-sink', f'{label}-app'
        self.sink_url, self.app_url = f'http://{self.sink_alias}:4318', f'http://{self.app_alias}:8000'

    def stop(self):
        for name in (self.app, self.sink):
            subprocess.run(['docker', 'rm', '-f', '-v', name], capture_output=True)
            if name in containers:
                containers.remove(name)

    def start(self, name, alias, command, env):
        env_args, process_env = [], dict(os.environ)
        for key, value in env.items():
            env_args += ['-e', key]  # Values stay out of argv and test output.
            process_env[key] = value
        containers.append(name)
        docker('run', '-d', '--name', name, '--network', f'{RUN}-net', '--network-alias', alias,
               *SECURITY, *env_args, f'{RUN}-app', *command, env=process_env)

    def start_sink(self, hang=False):
        self.start(self.sink, self.sink_alias, ['python', '/usr/src/app/sink.py'], {'SINK_HANG': '1'} if hang else {})
        self.wait(lambda: self.dump())  # Not /dep: that endpoint records outbound-call headers.

    def start_app(self, *command, endpoint=None, tracing='', **extra):
        env = {
            'WAIT_FOR_DB': 'false', 'GUNICORN_CONFIG_FILE': '/usr/src/app/gunicorn_config.py',
            'DEP_URL': f'{self.sink_url}/dep', 'HOST': SERVICE, 'DJANGO_SETTINGS_MODULE': 'core.settings',
            'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint or self.sink_url,
            'OTEL_BSP_SCHEDULE_DELAY': '5000',  # Deploy-level OTel env must not override our batch limits.
        }
        if tracing:
            env['INFRA_AGENT_TRACING'] = tracing
        self.start(self.app, self.app_alias, list(command) or ['run'], env | extra)

    def exec(self, container, *args):
        return docker('exec', container, *args, timeout=60)

    def client(self, *args):
        return self.exec(self.sink, *CLIENT, *args)

    def wait(self, probe, seconds=40):
        deadline, last = time.monotonic() + seconds, None
        while time.monotonic() < deadline:
            try:
                return probe()
            except Exception as error:
                last = error
                time.sleep(0.5)
        raise AssertionError(f'{self.label} did not become ready: {type(last).__name__}')

    def wait_for_app(self):
        self.wait(lambda: self.client('probe', self.app_url, '/ping/'))

    def dump(self):
        return json.loads(self.client('probe', 'http://127.0.0.1:4318', '/_dump'))

    def wait_dump(self, ready, seconds=15):
        deadline = time.monotonic() + seconds
        while True:
            dump = self.dump()
            if ready(dump['records']) or time.monotonic() > deadline:
                return dump
            time.sleep(0.3)

    def logs(self):
        result = subprocess.run(['docker', 'logs', self.app], capture_output=True, text=True)
        return result.stdout + result.stderr


def events(records):
    return [r['attrs'] for r in records if r['kind'] == 'log']


def span_name(record):
    """Outgoing calls are named after their site, which differs per stack."""
    return CALL if record['attrs'].get('server.address', '').endswith('-sink') else record['name']


def is_request(record):
    return record['kind'] == 'span' and record['name'].startswith('GET /')


def spans_by_trace(records):
    by_trace = {}
    for record in (r for r in records if r['kind'] == 'span'):
        by_trace.setdefault(record['trace_id'], set()).add(span_name(record))
    return by_trace


def exported_strings(records):
    """Names, scopes and attribute keys/values; random request IDs and trace IDs excluded."""
    for record in records:
        yield from (record.get('name', ''), record.get('scope', ''), record.get('service', ''))
        for key, value in record['attrs'].items():
            yield key
            if key != 'infra.request_id':
                yield str(value)


class ImageSmokeTests(unittest.TestCase):
    def stack(self, label, **sink_options):
        stack = Stack(label)
        self.addCleanup(stack.stop)
        stack.start_sink(**sink_options)
        return stack

    def assert_nothing_forbidden_exported(self, records):
        for text in exported_strings(records):
            for forbidden in FORBIDDEN:
                self.assertNotIn(forbidden, text)

    def assert_logs_are_quiet(self, stack, *hosts):
        logs = stack.logs()
        for needle in ('opentelemetry', 'Traceback', 'Retrying', *hosts):
            self.assertNotIn(needle, logs)

    def test_disabled_runs_the_original_command_and_exports_nothing(self):
        stack = self.stack('off')
        stack.start_app(tracing='false')
        stack.wait_for_app()
        stack.client('items', stack.app_url, '3', '1')
        command = stack.exec(stack.app, 'sh', '-c', "tr '\\0' ' ' </proc/1/cmdline")
        self.assertTrue(command.startswith('/usr/local/bin/python') or 'gunicorn' in command, command)
        self.assertNotIn('opentelemetry', command)
        self.assertNotIn('otel_bootstrap', command)
        time.sleep(1)
        dump = stack.dump()
        self.assertEqual((dump['records'], dump['rejected']), ([], []))

    def test_worker_compatibility(self):
        with self.subTest(mode='two preloaded threaded gunicorn workers with recycling'):
            self.check_gunicorn_workers()
        with self.subTest(mode='celery gevent worker'):
            self.check_celery_gevent()

    def check_gunicorn_workers(self):
        stack = self.stack('web')
        stack.start_app()
        stack.wait_for_app()
        started = time.time_ns()
        results = json.loads(stack.client('items', stack.app_url, '30', '8'))
        stack.client('probe', stack.app_url, '/healthcheck/')
        finished = time.time_ns()
        self.assertGreater(len({r['pid'] for r in results}), 2, 'two workers plus recycled replacements')
        self.assertLess(max(r['seconds'] for r in results), 5)
        want = 30
        dump = stack.wait_dump(lambda recs: sum(e['infra.event'] == 'request.finish' for e in events(recs)) >= want)
        records = dump['records']
        self.assertEqual(dump['rejected'], [])
        logs = [r for r in records if r['kind'] == 'log']
        starts = {r['attrs']['infra.request_id']: r for r in logs if r['attrs']['infra.event'] == 'request.start'}
        finishes = {r['attrs']['infra.request_id']: r for r in logs if r['attrs']['infra.event'] == 'request.finish'}
        self.assertEqual(len(starts), want)
        self.assertEqual(set(starts), set(finishes))
        for record in list(starts.values()) + list(finishes.values()):
            self.assertEqual(record['attrs']['http.route'], '/items/{pk}/')
            self.assertEqual(record['attrs']['http.request.method'], 'GET')
        self.assertTrue(all(len(i) == 32 and i == i.lower() and int(i, 16) >= 0 for i in starts))
        self.assertEqual({f['attrs']['http.response.status_code'] for f in finishes.values()}, {200})
        # The join evidence depends on: one trace ID and request ID across both logs and the span.
        django_spans = {r['attrs']['infra.request_id']: r for r in records
                        if is_request(r)}
        self.assertEqual(set(django_spans), set(starts))
        for request_id, span in django_spans.items():
            self.assertEqual(starts[request_id]['trace_id'], span['trace_id'])
            self.assertEqual(finishes[request_id]['trace_id'], span['trace_id'])
            self.assertEqual(len(span['trace_id']), 32)
            self.assertLessEqual(starts[request_id]['time_unix_nano'], finishes[request_id]['time_unix_nano'])
            for log in (starts[request_id], finishes[request_id]):  # UTC epoch nanoseconds, not local time.
                self.assertTrue(started - 60e9 <= log['time_unix_nano'] <= finished + 60e9)
        self.assertGreaterEqual(sum({REQUEST, CALL} <= names
                                    for names in spans_by_trace(records).values()), want)
        # Probe routes are excluded and nothing request-derived leaks.
        self.assert_nothing_forbidden_exported(records)
        self.assertNotIn('healthcheck', json.dumps(records))
        self.assertEqual({r['service'] for r in records}, {SERVICE})
        self.assertEqual({r['role'] for r in records if r['kind'] == 'span'}, {'server'})
        self.assertEqual({tuple(r['resource_keys']) for r in records}, {('infra.role', 'service.name')})
        stack.stop()

    def check_celery_gevent(self):
        stack = self.stack('celery')
        stack.start_app('celery', 'worker')
        records = stack.wait_dump(lambda recs: any(r.get('name') == TASK for r in recs), seconds=40)['records']
        self.assertTrue(any({TASK, CALL} <= names
                            for names in spans_by_trace(records).values()), spans_by_trace(records))
        self.assertEqual(stack.dump()['rejected'], [])
        self.assertEqual({r['role'] for r in records if r['kind'] == 'span'}, {'worker'})
        self.assert_nothing_forbidden_exported(records)
        stack.stop()

    def test_trace_context_is_neither_adopted_nor_propagated(self):
        stack = self.stack('prop')
        stack.start_app()
        stack.wait_for_app()
        stack.client('propagation', stack.app_url)
        dump = stack.wait_dump(lambda recs: any(e['infra.event'] == 'request.finish' for e in events(recs)))
        records = dump['records']
        self.assertTrue(any(is_request(r) for r in records))
        for record in records:  # A fresh trace per request, not the caller's.
            self.assertNotEqual(record['trace_id'], CALLER_TRACE_ID)
            self.assertNotEqual(record.get('parent'), CALLER_SPAN_ID)
        self.assertEqual([r for r in records if is_request(r)
                          and r['parent'] != ''], [])
        self.assertEqual(dump['dep'], [{'traceparent': False, 'tracestate': False}])

    def test_interrupted_request_leaves_start_without_finish(self):
        stack = self.stack('kill')
        stack.start_app()
        stack.wait_for_app()
        docker('exec', '-d', stack.sink, *CLIENT, 'hold', stack.app_url)
        dump = stack.wait_dump(lambda recs: any(e['infra.event'] == 'request.start' for e in events(recs)))
        starts = [e for e in events(dump['records']) if e['infra.event'] == 'request.start']
        self.assertEqual([e['http.route'] for e in starts], ['/hold/'])
        docker('kill', '--signal', 'KILL', stack.app)
        time.sleep(1)
        records = stack.dump()['records']
        self.assertEqual([e['infra.event'] for e in events(records)], ['request.start'])
        self.assertEqual([r for r in records if r['kind'] == 'span'], [])

    def test_without_an_agent_the_plain_command_runs(self):
        stack = self.stack('down')
        stack.start_app(endpoint='http://sink-unavailable.invalid:4318')
        stack.wait_for_app()
        self.assertEqual(len(json.loads(stack.client('items', stack.app_url, '3', '1'))), 3)
        self.assertNotIn('opentelemetry-instrument', stack.exec(stack.app, 'sh', '-c', "tr '\\0' ' ' </proc/1/cmdline"))
        self.assertEqual(stack.logs().count('infra-agent does not accept traces here; starting without tracing'), 1)
        self.assertEqual(stack.dump()['records'], [])
        self.assert_logs_are_quiet(stack, 'sink-unavailable')

    def test_requests_succeed_when_the_agent_goes_away(self):
        stack = self.stack('gone')
        stack.start_app(DEP_URL='')
        stack.wait_for_app()
        stack.client('items', stack.app_url, '3', '1')
        stack.wait_dump(lambda recs: any(is_request(r) for r in recs))
        docker('kill', stack.sink)
        results = json.loads(stack.exec(stack.app, *CLIENT, 'items', 'http://127.0.0.1:8000', '12', '4'))
        self.assertEqual(len(results), 12)
        self.assertLess(max(r['seconds'] for r in results), 5)
        time.sleep(2)  # Let the failing exporters run for a few batches.
        self.assert_logs_are_quiet(stack, 'gone-sink')

    def test_requests_and_shutdown_stay_bounded_with_a_hanging_sink(self):
        stack = self.stack('hang', hang=True)
        stack.start_app()
        stack.wait_for_app()
        results = json.loads(stack.client('items', stack.app_url, '25', '1'))  # Sequential: crosses 2+ recycles.
        worst = max(r['seconds'] for r in results)
        self.assertGreater(len({r['pid'] for r in results}), 2, 'workers recycled during the measurement')
        concurrent = json.loads(stack.client('items', stack.app_url, '30', '8'))
        self.assertLess(max(worst, max(r['seconds'] for r in concurrent)), 5)
        started = time.monotonic()
        docker('stop', '-t', '10', stack.app, timeout=60)
        stop_seconds = time.monotonic() - started
        exit_code = docker('inspect', '-f', '{{.State.ExitCode}}', stack.app)
        print(f'MEASURE hanging sink: slowest request {max(worst, max(r["seconds"] for r in concurrent)):.3f}s, '
              f'docker stop {stop_seconds:.2f}s, exit code {exit_code}', file=sys.stderr)
        self.assertLess(stop_seconds, 9)
        self.assertNotEqual(exit_code, '137', 'killed after the Docker grace period')
        self.assert_logs_are_quiet(stack, 'hang-sink')

    def test_forked_process_does_not_export_twice(self):
        stack = self.stack('fork')
        stack.start_app()
        stack.wait_for_app()
        stack.client('probe', stack.app_url, '/fork/')
        records = stack.wait_dump(lambda recs: sum(r['kind'] == 'span' for r in recs) >= 3, seconds=8)['records']
        time.sleep(1)  # A duplicate would arrive from the same flush interval; give it time.
        records = stack.dump()['records']
        span_ids = [r['span_id'] for r in records if r['kind'] == 'span']
        self.assertEqual(len(span_ids), len(set(span_ids)), 'a span was exported more than once')
        self.assertEqual(sum(span_name(r) == CALL for r in records if r['kind'] == 'span'), 1)

    def test_an_image_without_celery_and_psycopg_is_traced(self):
        """Images that only copy the scripts, like that of ads, have neither library."""
        stack = self.stack('lean')
        # The image has both, so make importing them fail. Not by sitecustomize: opentelemetry-instrument has its own.
        stack.start_app('bash', '-c', 'site=$(python -m site --user-site) && mkdir -p "$site" && '
                        'echo "$0" > "$site/lean.pth" && exec entrypoint run',
                        "import sys; sys.modules.update({'psycopg': None, 'opentelemetry.instrumentation.celery': None})")
        stack.wait_for_app()
        stack.client('items', stack.app_url, '3', '1')
        dump = stack.wait_dump(lambda records: sum(map(is_request, records)) >= 3)
        self.assertEqual(sum(map(is_request, dump['records'])), 3)
        self.assertNotIn('instrumentation unavailable', stack.logs())

    def test_unsupported_worker_class_runs_the_plain_command(self):
        stack = self.stack('gevent')
        stack.start_app(FIXTURE_WORKER_CLASS='gevent')
        stack.wait_for_app()
        stack.client('items', stack.app_url, '3', '1')
        time.sleep(1)
        dump = stack.dump()
        self.assertEqual((dump['records'], dump['rejected']), ([], []))
        notice = 'infra-agent tracing does not support this gunicorn worker class; starting without tracing'
        self.assertEqual(stack.logs().count(notice), 1)
        self.assertNotIn('opentelemetry-instrument', stack.exec(stack.app, 'sh', '-c', "tr '\\0' ' ' </proc/1/cmdline"))


if __name__ == '__main__':
    unittest.main()
