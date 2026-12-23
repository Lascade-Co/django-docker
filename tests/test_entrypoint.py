import json
import os
from pathlib import Path
import socket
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

    def listening_agent(self):
        """Something that accepts connections, standing in for infra-agent."""
        server = self.enterContext(socket.create_server(('127.0.0.1', 0)))
        return {'HOST': 'shop.example.test', 'DJANGO_SETTINGS_MODULE': 'core.settings',
                'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{server.getsockname()[1]}'}

    def test_disabled_has_identical_command(self):
        env = self.listening_agent() | {'INFRA_AGENT_TRACING': 'false'}
        self.assertEqual(self.run_entrypoint('run', **env), [
            ['gunicorn', ['core.wsgi:application', '-b', '0.0.0.0:8000', '--config', str(self.config)], 'core.settings'],
        ])
        self.assertEqual(self.run_entrypoint('celery', 'worker', **env), [
            ['celery', ['-A', 'core', 'worker', '--pool=gevent', '-c', '20', '-l', 'INFO'], 'core.settings'],
        ])

    def test_on_by_default_with_the_applications_own_settings(self):
        env = self.listening_agent()
        del env['DJANGO_SETTINGS_MODULE']
        with (self.root / 'manage.py').open('a') as manage:
            manage.write('os.environ.setdefault("DJANGO_SETTINGS_MODULE", "flight_api.settings")\n')
        for args, command in ((('run',), 'gunicorn'), (('celery', 'worker'), 'celery')):
            with self.subTest(args=args):
                [[launcher, argv, settings]] = self.run_entrypoint(*args, **env)
                self.assertEqual(launcher, 'opentelemetry-instrument')
                self.assertEqual(settings, 'flight_api.settings')
                self.assertEqual(argv.count(command), 1)
        [[_, _, settings]] = self.run_entrypoint('run', DJANGO_SETTINGS_MODULE='custom.settings', **env)
        self.assertEqual(settings, 'custom.settings')

    def test_where_tracing_cannot_work_the_plain_command_runs_with_one_fixed_line(self):
        needs = 'infra-agent tracing needs HOST and the Django settings module; starting without tracing'
        absent = 'infra-agent does not accept traces here; starting without tracing'
        complete = self.listening_agent()
        for change, line in (({'HOST': ''}, needs), ({'DJANGO_SETTINGS_MODULE': ''}, needs),
                             ({'OTEL_EXPORTER_OTLP_ENDPOINT': 'not-an-address'}, absent),
                             ({'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:1'}, absent)):
            with self.subTest(change=change):
                result = subprocess.run(
                    ['bash', str(ENTRYPOINT), 'run'], cwd=self.root, env=self.env | complete | change,
                    check=True, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(json.loads(result.stdout)[0], 'gunicorn')
                self.assertEqual(result.stderr.splitlines(), [line])

    def test_non_worker_commands_remain_uninstrumented(self):
        env = self.listening_agent()
        self.assertEqual(self.run_entrypoint('celery', 'beat', **env), [
            ['celery', ['-A', 'core', 'beat', '-l', 'info'], 'core.settings'],
        ])
        self.assertEqual(self.run_entrypoint('manual', 'unchanged', **env), [
            ['manual', ['unchanged'], 'core.settings'],
        ])
        self.assertEqual(self.run_entrypoint(
            'run', DISABLE_GUNICORN='true', COLLECTSTATIC='true', WAIT_FOR_DB='true',
            RUN_MIGRATIONS='true', **env,
        ), [
            ['manage.py', ['collectstatic', '--noinput'], 'core.settings'],
            ['wait-for-db', [], 'core.settings'],
            ['manage.py', ['migrate', '--noinput'], 'core.settings'],
            ['manage.py', ['runserver', '0.0.0.0:8000'], 'core.settings'],
        ])
