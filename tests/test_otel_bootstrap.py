import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import django.conf

if not django.conf.settings.configured:
    django.conf.settings.configure(ALLOWED_HOSTS=['testserver'])

from django.test import RequestFactory, override_settings
from django.urls import path

from otel_bootstrap import launch_plan, traced_argv
from request_start import (
    EXCLUDED_URLS, redact_span_attributes, request_attributes, request_events,
)


urlpatterns = [path('items/<int:pk>/', lambda request, pk: None), path('', lambda request: None)]

COMPLETE = {
    'INFRA_AGENT_TRACING': 'true', 'OTEL_SERVICE_NAME': 'fixture',
    'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://agent:4318',
    'OTEL_EXPORTER_OTLP_HEADERS': 'Authorization=Bearer%20synthetic-token',
}
INCOMPLETE_LINE = 'infra-agent tracing requested but configuration incomplete; starting without tracing'
WORKER_LINE = 'infra-agent tracing requested but gunicorn worker class is unsupported; starting without tracing'


class BootstrapTests(unittest.TestCase):
    def test_opt_in_argv(self):
        argv = ['gunicorn', 'core.wsgi:application', '--config', 'path with spaces']
        self.assertEqual(traced_argv(argv,{}),argv)
        self.assertEqual(traced_argv(argv, COMPLETE | {'INFRA_AGENT_TRACING': 'false'}), argv)
        enabled = traced_argv(argv, COMPLETE)
        self.assertEqual(enabled[0], 'opentelemetry-instrument')
        self.assertEqual(enabled[-len(argv):], argv)

    def test_no_implicit_export_destination(self):
        argv = ['gunicorn']
        for endpoint in ('', 'not-an-endpoint', 'http://app:bogus', 'http://user:pass@agent:4318',
                         'http://agent:4318?query=yes', 'http://agent:4318/#fragment'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(traced_argv(argv, COMPLETE | {'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint}), argv)

    def test_every_required_setting_is_needed(self):
        for name, bad in (('OTEL_SERVICE_NAME', ''), ('OTEL_SERVICE_NAME', '  '),
                          ('OTEL_EXPORTER_OTLP_HEADERS', ''), ('OTEL_EXPORTER_OTLP_HEADERS', 'X-Other=1')):
            with self.subTest(name=name, value=bad):
                self.assertEqual(traced_argv(['gunicorn'], COMPLETE | {name: bad}), ['gunicorn'])
        for name in ('OTEL_SERVICE_NAME', 'OTEL_EXPORTER_OTLP_ENDPOINT', 'OTEL_EXPORTER_OTLP_HEADERS'):
            with self.subTest(missing=name):
                env = {k: v for k, v in COMPLETE.items() if k != name}
                self.assertEqual(traced_argv(['gunicorn'], env), ['gunicorn'])

    def test_incomplete_configuration_prints_one_value_free_line(self):
        env = COMPLETE | {'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://user:pass-synthetic@collector-synthetic:4318'}
        argv, line = launch_plan(['gunicorn'], env)
        self.assertEqual((argv, line), (['gunicorn'], INCOMPLETE_LINE))
        for value in ('pass-synthetic', 'collector-synthetic', 'synthetic-token', 'fixture'):
            self.assertNotIn(value, line)
        self.assertEqual(launch_plan(['gunicorn'], {}), (['gunicorn'], None))
        self.assertEqual(launch_plan(['gunicorn'], {'INFRA_AGENT_TRACING': 'false'}), (['gunicorn'], None))

    def test_worker_class_gate(self):
        import io
        import os
        from contextlib import redirect_stderr
        from unittest.mock import patch
        from gunicorn.app.wsgiapp import WSGIApplication
        import otel_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'config-runs'
            command = Path(tmp) / 'gunicorn'
            command.write_text('from gunicorn.app.wsgiapp import run\nrun()\n')
            cases = [
                ('', '', [], 'sync'),
                ('threads = 4', '', [], 'gthread'),
                ('worker_class = "gthread"', '', [], 'gthread'),
                ('worker_class = "gevent"', '', [], 'gevent'),
                ('worker_class = "gthread"', '-kgevent', [], 'gevent'),
                ('worker_class = "gthread"', '--worker-clas gevent', [], 'gevent'),
                ('worker_class = "gthread"', '--worker-class eventlet', [], 'eventlet'),
                ('worker_class = "gthread"', '', ['-kgevent'], 'gevent'),
                ('worker_class = "gevent"', '-keventlet', ['--worker-class=sync'], 'sync'),
            ]
            for i, (source, flags, extra, expected) in enumerate(cases):
                with self.subTest(source=source, flags=flags, extra=extra):
                    config = Path(tmp) / f'gunicorn config {i}.py'
                    marker.write_text('')
                    config.write_text(f'with open({str(marker)!r}, "a") as f:\n    f.write("x")\n{source}\n')
                    args = ['gunicorn', 'core.wsgi:application', '--config', str(config), *extra]
                    stderr = io.StringIO()
                    env = COMPLETE | {'GUNICORN_CMD_ARGS': flags}
                    # Let Gunicorn do real config/CLI resolution. Stop just before starting the server.
                    with (patch.dict(os.environ, env), patch.object(sys, 'argv', args[:]),
                          patch.object(sys, 'path', sys.path[:]), patch.dict(sys.modules),
                          patch.object(otel_bootstrap, 'which', return_value=str(command)),
                          patch.object(otel_bootstrap, '_install') as install,
                          patch.object(WSGIApplication, 'run', autospec=True) as serve,
                          redirect_stderr(stderr)):
                        plan, notice = launch_plan(args, env)
                        if plan is args:
                            WSGIApplication().run()
                        else:
                            otel_bootstrap._run_instrumented(args)
                        serve.assert_called_once()
                        self.assertEqual(serve.call_args.args[0].cfg.worker_class_str, expected)
                        if expected in ('sync', 'gthread'):
                            install.assert_called_once_with('gunicorn')
                            self.assertEqual((notice, stderr.getvalue()), (None, ''))
                        else:
                            install.assert_not_called()
                            self.assertEqual([notice] if notice else stderr.getvalue().splitlines(), [WORKER_LINE])
                        self.assertEqual(marker.read_text(), 'x')

    def test_bad_server_config_is_not_executed_at_launch_planning(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'executed'
            config = Path(tmp) / 'gunicorn_conf.py'
            config.write_text(f'open({str(marker)!r}, "w").close()\nraise RuntimeError("synthetic config failure")\n')
            launch_plan(['gunicorn', '--config', str(config)], COMPLETE)
            self.assertFalse(marker.exists())

    def test_celery_worker_remains_independent(self):
        celery = ['celery', '-A', 'core', 'worker', '--pool=gevent']
        self.assertEqual(launch_plan(celery, COMPLETE)[0][0], 'opentelemetry-instrument')

    def test_opentelemetry_pins_are_exact_and_complete(self):
        pins = {}
        for line in (ROOT / 'requirements.txt').read_text().splitlines():
            if line.startswith('opentelemetry'):
                self.assertRegex(line, r'^[a-z0-9-]+==[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:b[0-9]+)?$')
                name, version = line.split('==')
                pins[name] = version
        self.assertEqual(pins['opentelemetry-api'], '1.39.1')
        self.assertEqual(pins['opentelemetry-sdk'], '1.39.1')
        for name in ('distro', 'exporter-otlp-proto-http', 'instrumentation-django', 'instrumentation-psycopg',
                     'instrumentation-redis', 'instrumentation-requests', 'instrumentation-celery'):
            self.assertIn(f'opentelemetry-{name}', pins)


class RequestEvidenceTests(unittest.TestCase):
    @override_settings(ROOT_URLCONF=__name__)
    def test_redacts_request_start(self):
        request = RequestFactory().get('/items/712409/?user_id=synthetic-query',
                                       headers={'X-Test': 'synthetic-header'})
        start = request_attributes(request, 'request.start', 'a' * 32)
        encoded_start = json.dumps(start)
        self.assertNotIn('user_id', encoded_start)
        for value in ('712409', 'synthetic-query', 'synthetic-header'):
            self.assertNotIn(value, encoded_start)
        self.assertEqual(start, {
            'http.route': 'items/<int:pk>/',
            'http.request.method': 'GET',
            'infra.event': 'request.start',
            'infra.request_id': 'a' * 32,
        })

    @override_settings(ROOT_URLCONF=__name__)
    def test_unmatched_route_is_unknown_but_root_is_a_template(self):
        factory = RequestFactory()
        for url, expected in (('/no-such-path/', 'unknown'), ('/', '/')):
            with self.subTest(url=url):
                attrs = request_attributes(factory.get(url), 'request.start', 'b' * 32)
                self.assertEqual(attrs['http.route'], expected)

    @override_settings(ROOT_URLCONF=__name__)
    def test_start_and_finish_share_a_random_request_id(self):
        class Span:
            def __init__(self):
                self.attributes = {}

            def get_span_context(self):
                return type('Context', (), {'is_valid': True})()

            def set_attribute(self, key, value):
                self.attributes[key] = value

        class Response:
            status_code = 204

        emitted = []
        start, finish = request_events(lambda span, attrs: emitted.append(attrs))
        factory = RequestFactory()
        first, second = factory.get('/items/1/?q=x'), factory.get('/items/2/?q=y')
        start(Span(), first), start(Span(), second)
        finish(Span(), first, Response())

        ids = [event['infra.request_id'] for event in emitted]
        self.assertEqual([event['infra.event'] for event in emitted],
                         ['request.start', 'request.start', 'request.finish'])
        self.assertTrue(all(re.fullmatch(r'[0-9a-f]{32}', value) for value in ids))
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(ids[2], ids[0])
        self.assertEqual(emitted[2]['http.response.status_code'], 204)
        self.assertNotIn('http.response.status_code', emitted[0])

    @override_settings(ROOT_URLCONF=__name__)
    def test_invalid_span_emits_nothing(self):
        class Span:
            def get_span_context(self):
                return type('Context', (), {'is_valid': False})()

        emitted = []
        start, _ = request_events(lambda span, attrs: emitted.append(attrs))
        start(Span(), RequestFactory().get('/'))
        self.assertEqual(emitted, [])

    @override_settings(ROOT_URLCONF=__name__)
    def test_telemetry_errors_never_reach_the_app(self):
        class Span:
            def get_span_context(self):
                return type('Context', (), {'is_valid': True})()

            def set_attribute(self, key, value):
                raise RuntimeError('synthetic telemetry failure')

        class Response:
            status_code = 200

        def broken_emit(span, attrs):
            raise RuntimeError('synthetic exporter failure')

        request = RequestFactory().get('/items/1/')
        for emit in (broken_emit, lambda span, attrs: None):
            with self.subTest(emit=emit.__name__):
                start, finish = request_events(emit)
                start(Span(), request)  # Must not raise.
                request._infra_request_evidence = {
                    'http.route': 'x', 'http.request.method': 'GET', 'infra.event': 'request.start',
                    'infra.request_id': 'c' * 32,
                }
                finish(Span(), request, Response())  # Must not raise.
        start, finish = request_events(broken_emit)
        finish(Span(), request, object())  # A response without a status code must not raise either.

    def test_health_probes_are_excluded_exactly(self):
        pattern = re.compile(EXCLUDED_URLS)
        for url in ('/healthcheck/', '/ping/', 'http://localhost:8000/healthcheck/'):
            self.assertIsNotNone(pattern.search(url), url)
        for url in ('/', '/ping/other/', '/api/healthcheck/', '/pings/', '/x/?next=/ping/'):
            self.assertIsNone(pattern.search(url), url)


class SpanRedactionTests(unittest.TestCase):
    def test_django_span_keeps_only_allowlisted_attributes(self):
        attrs = {
            'http.response.status_code': 200, 'http.method': 'GET', 'http.route': 'items/<int:pk>/synthetic-raw',
            'infra.route_template': 'items/<int:pk>/', 'infra.request_id': 'a' * 32,
            'http.url': 'http://host/items/712409/?user_id=synthetic', 'http.target': '/items/712409/',
            'url.query': 'user_id=synthetic', 'http.user_agent': 'synthetic-agent', 'net.peer.ip': '203.0.113.9',
            'exception.message': 'synthetic', 'db.statement': 'SELECT synthetic',
        }
        self.assertEqual(redact_span_attributes('opentelemetry.instrumentation.django', attrs), {
            'http.response.status_code': 200, 'http.request.method': 'GET',
            'http.route': 'items/<int:pk>/', 'infra.request_id': 'a' * 32,
        })

    def test_other_scopes_keep_only_a_valid_status(self):
        attrs = {'db.statement': 'SELECT synthetic', 'http.url': 'http://host/x?y=1', 'http.status_code': 503,
                 'redis.args': 'synthetic', 'celery.task_name': 'synthetic.task'}
        for scope in ('opentelemetry.instrumentation.requests', 'opentelemetry.instrumentation.psycopg',
                      'opentelemetry.instrumentation.redis', 'opentelemetry.instrumentation.celery'):
            with self.subTest(scope=scope):
                self.assertEqual(redact_span_attributes(scope, attrs), {'http.response.status_code': 503})
                self.assertEqual(redact_span_attributes(scope, attrs | {'http.status_code': 'x'}), {})
        self.assertIsNone(redact_span_attributes('application.scope', attrs))

    def test_django_defaults_are_unknown_and_malformed_ids_dropped(self):
        attrs = {'http.method': 'BREW', 'infra.request_id': 'not-hex-synthetic'}
        self.assertEqual(redact_span_attributes('opentelemetry.instrumentation.django', attrs),
                         {'http.route': 'unknown'})
