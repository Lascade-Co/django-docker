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

from otel_bootstrap import host_endpoint, launch_plan, reachable, service_name, settings_module
from request_start import EXCLUDED_URLS, describe_span, request_attributes, request_events, route_template


urlpatterns = [path('items/<int:pk>/', lambda request, pk: None), path('', lambda request: None)]

COMPLETE = {
    'HOST': 'shop.example.test', 'DJANGO_SETTINGS_MODULE': 'core.settings',
    'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://agent:4318',
}
INCOMPLETE_LINE = 'infra-agent tracing needs HOST and the Django settings module; starting without tracing'
UNREACHABLE_LINE = 'infra-agent does not accept traces here; starting without tracing'
WORKER_LINE = 'infra-agent tracing does not support this gunicorn worker class; starting without tracing'


def plan(argv, env, listening=True):
    return launch_plan(argv, env, probe=lambda url: listening)


class BootstrapTests(unittest.TestCase):
    def test_on_by_default_where_the_agent_listens(self):
        argv = ['gunicorn', 'core.wsgi:application', '--config', 'path with spaces']
        for env in (COMPLETE, COMPLETE | {'INFRA_AGENT_TRACING': 'true'}):
            enabled, notice = plan(argv, env)
            self.assertEqual((enabled[0], notice), ('opentelemetry-instrument', None))
            self.assertEqual(enabled[-len(argv):], argv)
        self.assertEqual(plan(argv, COMPLETE | {'INFRA_AGENT_TRACING': 'false'}), (argv, None))
        self.assertEqual(plan(argv, COMPLETE, listening=False), (argv, UNREACHABLE_LINE))

    def test_unusable_agent_address(self):
        for endpoint in ('not-an-endpoint', 'http://app:bogus', 'http://user:pass@agent:4318',
                         'http://agent:4318?query=yes', 'http://agent:4318/#fragment'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(plan(['gunicorn'], COMPLETE | {'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint}),
                                 (['gunicorn'], UNREACHABLE_LINE))

    def test_the_service_is_named_after_its_host(self):
        self.assertEqual(service_name({'HOST': ' Shop.Example.test '}), 'shop.example.test')
        for host in ('', 'localhost', '*', '127.0.0.1', 'a.test,b.test', 'http://a.test', 'a.test:8000', '-a.test'):
            with self.subTest(host=host):
                self.assertEqual(service_name({'HOST': host}), '')
                self.assertEqual(plan(['gunicorn'], COMPLETE | {'HOST': host}), (['gunicorn'], INCOMPLETE_LINE))

    def test_settings_come_from_the_application(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            before = os.getcwd()
            os.chdir(tmp)
            try:
                env = {k: v for k, v in COMPLETE.items() if k != 'DJANGO_SETTINGS_MODULE'}
                self.assertEqual(settings_module(env), '')
                self.assertEqual(plan(['gunicorn'], env), (['gunicorn'], INCOMPLETE_LINE))
                Path('manage.py').write_text('def main():\n    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "flight_api.settings")\n')
                self.assertEqual(settings_module(env), 'flight_api.settings')
                self.assertEqual(settings_module(env | {'DJANGO_SETTINGS_MODULE': 'x.y'}), 'x.y')
                self.assertEqual(plan(['gunicorn'], env)[1], None)
            finally:
                os.chdir(before)

    def test_reachable(self):
        import socket
        with socket.create_server(('127.0.0.1', 0)) as server:
            url = f'http://127.0.0.1:{server.getsockname()[1]}'
            self.assertTrue(reachable(url))
        self.assertFalse(reachable(url))

    def test_the_agent_is_found_on_the_containers_own_server(self):
        head = 'Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n'
        overlay = 'eth0\t0001000A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n'
        default = 'eth1\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n'
        self.assertEqual(host_endpoint(head + overlay + default), 'http://172.18.0.1:4318')
        for routes in ('', head, head + overlay, head + default.replace('010012AC', '00000000'), head + 'x y\n'):
            self.assertEqual(host_endpoint(routes), '')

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
                        command_line, notice = plan(args, env)
                        if command_line is args:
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
            plan(['gunicorn', '--config', str(config)], COMPLETE)
            self.assertFalse(marker.exists())

    def test_celery_worker_remains_independent(self):
        celery = ['celery', '-A', 'core', 'worker', '--pool=gevent']
        self.assertEqual(plan(celery, COMPLETE)[0][0], 'opentelemetry-instrument')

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
            'http.route': '/items/{pk}/',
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


class RouteTemplateTests(unittest.TestCase):
    def test_path_and_regex_routes_read_the_same(self):
        for route, expected in (
            ('', '/'),
            ('items/<int:pk>/', '/items/{pk}/'),
            ('u/<slug>/posts/<uuid:post_id>', '/u/{slug}/posts/{post_id}'),
            (r'^ships/(?P<pk>[^/.]+)/$', '/ships/{pk}/'),
            (r'^ships/(?P<pk>[^/.]+)\.(?P<format>[a-z0-9]+)/?$', '/ships/{pk}.{format}/'),
            (r'api/v1/^ships/(?P<pk>(?:\d+|[()x]))/near/\Z', '/api/v1/ships/{pk}/near/'),
            (r'^old/(\d+)/?$', '/old/{arg}/'),
            ('broken/(?P<pk', '/broken/{arg}'),
        ):
            with self.subTest(route=route):
                self.assertEqual(route_template(route), expected)
        self.assertLessEqual(len(route_template('x/' * 400)), 200)


class SpanTests(unittest.TestCase):
    def describe(self, scope, attrs, events=()):
        return describe_span(f'opentelemetry.instrumentation.{scope}', attrs, events)

    def test_request(self):
        attrs = {
            'http.response.status_code': 200, 'http.method': 'GET', 'http.route': 'raw',
            'infra.route_template': '/items/{pk}/', 'infra.request_id': 'a' * 32,
            'http.url': 'http://host/items/712409/?user_id=synthetic', 'http.target': '/items/712409/',
            'url.query': 'user_id=synthetic', 'http.user_agent': 'synthetic-agent', 'net.peer.ip': '203.0.113.9',
        }
        self.assertEqual(self.describe('django', attrs), ('GET /items/{pk}/', {
            'http.response.status_code': 200, 'http.request.method': 'GET',
            'http.route': '/items/{pk}/', 'infra.request_id': 'a' * 32,
        }))
        self.assertEqual(self.describe('django', {'http.method': 'BREW', 'infra.request_id': 'not-hex'}),
                         ('HTTP unknown', {'http.route': 'unknown'}))

    def test_query_is_readable_without_its_values(self):
        for statement, name, text in (
            ('SELECT "vessel"."id" FROM "vessel" WHERE "vessel"."mmsi" = %s LIMIT 21', 'SELECT vessel',
             'SELECT "vessel"."id" FROM "vessel" WHERE "vessel"."mmsi" = %s LIMIT ?'),
            ("select * from public.users u where email = 'jo''s@example.test' and age > 42", 'SELECT users',
             'select * from public.users u where email = ? and age > ?'),
            ('INSERT INTO "t1" ("a", "b", "c", "d", "e") VALUES (%s, %s, %s, %s, %s)', 'INSERT t1',
             'INSERT INTO "t1" ("a", "b", "c", "d", "e") VALUES (%s, …)'),
            ('UPDATE "t" SET "x2" = -1.5', 'UPDATE t', 'UPDATE "t" SET "x2" = ?'),
            ('BEGIN', 'BEGIN', 'BEGIN'),
        ):
            with self.subTest(statement=statement):
                self.assertEqual(self.describe('psycopg', {'db.statement': statement, 'db.statement.parameters': 'secret'}),
                                 (name, {'db.system.name': 'postgresql', 'db.query.text': text}))
        name, attrs = self.describe('psycopg', {'db.statement': 'SELECT ' + '"c", ' * 5000})
        self.assertLessEqual(len(attrs['db.query.text']), 1000)
        self.assertEqual(self.describe('psycopg', {}), ('query', {'db.system.name': 'postgresql'}))

    def test_outgoing_call_names_the_site_and_path_only(self):
        self.assertEqual(
            self.describe('requests', {'http.method': 'GET', 'http.status_code': 503,
                                       'http.url': f'https://user:pw@api.example.test:8443/v1/ships/{"k" * 41}/?api_key=synthetic#x'}),
            ('GET api.example.test', {'http.response.status_code': 503, 'http.request.method': 'GET',
                                      'server.address': 'api.example.test', 'url.path': '/v1/ships/{id}/'}))
        self.assertEqual(self.describe('requests', {}), ('HTTP unknown', {}))

    def test_redis_and_celery(self):
        self.assertEqual(self.describe('redis', {'db.statement': 'SET ? ?\nEXPIRE ? ?'}),
                         ('redis SET', {'db.system.name': 'redis', 'db.query.text': 'SET ? ? EXPIRE ? ?'}))
        self.assertEqual(self.describe('celery', {'celery.task_name': 'ships.refresh', 'celery.action': 'run'}),
                         ('celery ships.refresh', {'celery.task': 'ships.refresh'}))
        self.assertEqual(self.describe('celery', {'celery.task_name': 'ships.refresh', 'celery.action': 'apply_async'})[0],
                         'celery send ships.refresh')

    def test_error_says_what_and_where(self):
        stack = ('Traceback (most recent call last):\n'
                 '  File "/usr/src/app/ships/views.py", line 42, in get\n    load()\n'
                 '  File "/home/django/.local/lib/python3.12/site-packages/psycopg/cursor.py", line 97, in execute\n    raise ex\n'
                 'psycopg.errors.QueryCanceled: canceling statement\n')
        events = [('exception', {'exception.type': 'Older'}), ('exception', {'exception.type': 'psycopg.errors.QueryCanceled',
                  'exception.message': 'canceling statement\ndue to timeout', 'exception.stacktrace': stack})]
        _, attrs = self.describe('django', {'infra.route_template': '/'}, events)
        self.assertEqual({k: v for k, v in attrs.items() if k != 'http.route'}, {
            'exception.type': 'psycopg.errors.QueryCanceled', 'exception.message': 'canceling statement due to timeout',
            'code.file.path': 'ships/views.py', 'code.line.number': 42, 'code.function.name': 'get'})

    def test_other_scopes_are_dropped(self):
        for scope in ('application.scope', '', 'opentelemetry.instrumentation.other'):
            self.assertIsNone(describe_span(scope, {'db.statement': 'SELECT 1'}))
