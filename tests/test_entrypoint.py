import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ENTRYPOINT = Path(__file__).resolve().parents[1] / 'scripts' / 'entrypoint.sh'


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        for cmd in ('gunicorn', 'celery', 'opentelemetry-instrument', 'wait-for-db', 'manual'):
            stub = self.root / cmd
            stub.write_text(
                f'#!{os.sys.executable}\n'
                'import json, os, sys\n'
                'print(json.dumps([os.path.basename(sys.argv[0]), sys.argv[1:], '
                'os.environ.get("DJANGO_SETTINGS_MODULE")]))\n'
            )
            stub.chmod(0o755)
        (self.root / 'opentelemetry.py').write_text('raise SystemExit("unexpected OTel import")\n')
        (self.root / 'manage.py').write_text(
            'import json, os, sys\n'
            'print(json.dumps(["manage.py", sys.argv[1:], os.getenv("DJANGO_SETTINGS_MODULE")]))\n'
        )
        self.config = self.root / 'gunicorn config.py'
        self.config.touch()
        self.env = {
            'PATH': f'{tmp}:{Path(os.sys.executable).parent}:/bin:/usr/bin',
            'PYTHONPATH': tmp,
            'PYTHONDONTWRITEBYTECODE': '1',
            'GUNICORN_CONFIG_FILE': str(self.config),
            'WSGI_MODULE': 'core.wsgi:application',
            'PORT': '8000',
            'COLLECTSTATIC': 'false',
            'WAIT_FOR_DB': 'false',
            'RUN_MIGRATIONS': 'false',
        }

    def run_entrypoint(self, *args, **env):
        result = subprocess.run(
            ['bash', str(ENTRYPOINT), *args], cwd=self.root, env=self.env | env,
            check=True, capture_output=True, text=True, timeout=5,
        )
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_disabled_has_identical_command(self):
        for env in ({}, {'INFRA_AGENT_TRACING': 'false'}):
            with self.subTest(env=env):
                self.assertEqual(self.run_entrypoint('run', **env), [
                    ['gunicorn', ['core.wsgi:application', '-b', '0.0.0.0:8000', '--config',
                                  str(self.config)], None],
                ])
                self.assertEqual(self.run_entrypoint('celery', 'worker', **env), [
                    ['celery', ['-A', 'core', 'worker', '--pool=gevent', '-c', '20', '-l', 'INFO'], None],
                ])

    def test_enabled_sets_settings_once(self):
        env = {
            'INFRA_AGENT_TRACING': 'true', 'OTEL_SERVICE_NAME': 'fixture',
            'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:4318',
            'OTEL_EXPORTER_OTLP_HEADERS': 'Authorization=Bearer%20synthetic-token',
        }
        for args, command in ((('run',), 'gunicorn'), (('celery', 'worker'), 'celery')):
            with self.subTest(args=args):
                [[launcher, argv, settings]] = self.run_entrypoint(*args, **env)
                self.assertEqual(launcher, 'opentelemetry-instrument')
                self.assertEqual(settings, 'core.settings')
                self.assertEqual(argv.count(command), 1)
        [[_, _, settings]] = self.run_entrypoint('run', DJANGO_SETTINGS_MODULE='custom.settings', **env)
        self.assertEqual(settings, 'custom.settings')

    def test_incomplete_tracing_runs_the_plain_command_with_one_fixed_line(self):
        complete = {
            'INFRA_AGENT_TRACING': 'true', 'OTEL_SERVICE_NAME': 'fixture-synthetic',
            'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://collector-synthetic:4318',
            'OTEL_EXPORTER_OTLP_HEADERS': 'Authorization=Bearer%20synthetic-token',
        }
        for missing in ('OTEL_EXPORTER_OTLP_HEADERS', 'OTEL_SERVICE_NAME', 'OTEL_EXPORTER_OTLP_ENDPOINT'):
            with self.subTest(missing=missing):
                env = {k: v for k, v in complete.items() if k != missing}
                result = subprocess.run(
                    ['bash', str(ENTRYPOINT), 'run'], cwd=self.root, env=self.env | env,
                    check=True, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(json.loads(result.stdout)[0], 'gunicorn')
                self.assertEqual(result.stderr.splitlines(), [
                    'infra-agent tracing requested but configuration incomplete; starting without tracing',
                ])

    def test_non_worker_commands_remain_uninstrumented(self):
        env = {'INFRA_AGENT_TRACING': 'true', 'OTEL_SERVICE_NAME': 'fixture',
               'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:4318',
               'OTEL_EXPORTER_OTLP_HEADERS': 'Authorization=Bearer%20synthetic-token'}
        self.assertEqual(self.run_entrypoint('celery', 'beat', **env), [
            ['celery', ['-A', 'core', 'beat', '-l', 'info'], None],
        ])
        self.assertEqual(self.run_entrypoint('manual', 'unchanged', **env), [
            ['manual', ['unchanged'], None],
        ])
        self.assertEqual(self.run_entrypoint(
            'run', DISABLE_GUNICORN='true', COLLECTSTATIC='true', WAIT_FOR_DB='true',
            RUN_MIGRATIONS='true', **env,
        ), [
            ['manage.py', ['collectstatic', '--noinput'], None],
            ['wait-for-db', [], None],
            ['manage.py', ['migrate', '--noinput'], None],
            ['manage.py', ['runserver', '0.0.0.0:8000'], None],
        ])
