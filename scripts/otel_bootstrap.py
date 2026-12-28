#!/usr/bin/env python3
"""Run the application server under a constrained OTLP setup, when infra-agent on this server accepts traces.

Every message printed here is a fixed line: no configured value (endpoint,
service name, path) is ever logged.
"""
from importlib.metadata import entry_points
import logging
import os
from pathlib import Path
import re
import runpy
from shutil import which
import socket
import sys
import time
from typing import Mapping
from urllib.parse import urlsplit

NOTICE_INCOMPLETE = 'infra-agent tracing needs HOST and the Django settings module; starting without tracing'
NOTICE_UNREACHABLE = 'infra-agent does not accept traces here; starting without tracing'
NOTICE_WORKER = 'infra-agent tracing does not support this gunicorn worker class; starting without tracing'
NOTICE_UNAVAILABLE = 'infra-agent tracing bootstrap unavailable; starting without tracing'
_SUPPORTED_WORKERS = ('sync', 'gthread')
AGENT_PORT = 4318


def _usable_endpoint(value: str) -> bool:
    if not value or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        parts = urlsplit(value)
        parts.port  # Validate the optional port.
    except ValueError:
        return False
    return (
        parts.scheme in ('http', 'https') and bool(parts.hostname)
        and parts.username is None and parts.password is None
        and '?' not in value and '#' not in value
    )


def host_endpoint(routes: str) -> str:
    """infra-agent on the server this container runs on: the container's default gateway, from /proc/net/route."""
    for line in routes.splitlines()[1:]:
        fields = line.split()
        if len(fields) > 7 and fields[1] == '00000000' and fields[7] == '00000000' and re.fullmatch('[0-9A-F]{8}', fields[2]):
            address = '.'.join(str(b) for b in reversed(bytes.fromhex(fields[2])))
            if address != '0.0.0.0':
                return f'http://{address}:{AGENT_PORT}'
    return ''


def endpoint(env: Mapping[str, str]) -> str:
    """The configured agent address, or the one on this container's own server."""
    if env.get('OTEL_EXPORTER_OTLP_ENDPOINT'):
        return env['OTEL_EXPORTER_OTLP_ENDPOINT']
    try:
        return host_endpoint(Path('/proc/net/route').read_text())
    except OSError:
        return ''


def service_name(env: Mapping[str, str]) -> str:
    """HOST is the service's public name in every deploy, and its name in infra. A name infra can't have gives none."""
    host = env.get('HOST', '').strip().lower()
    return host if re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*', host) else ''


def settings_module(env: Mapping[str, str]) -> str:
    """The settings the application itself would use. A wrong guess would keep it from starting, so none is made."""
    if env.get('DJANGO_SETTINGS_MODULE'):
        return env['DJANGO_SETTINGS_MODULE']
    try:
        found = re.search(r"""DJANGO_SETTINGS_MODULE['"]\s*,\s*['"]([\w.]+)['"]""", Path('manage.py').read_text())
    except (OSError, UnicodeDecodeError):
        found = None
    return found[1] if found else ''


def reachable(url: str) -> bool:
    """Whether anything listens there. Development machines and servers with traces off have nothing."""
    parts = urlsplit(url)
    try:
        socket.create_connection((parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)), timeout=1).close()
        return True
    except OSError:
        return False


def launch_plan(argv, env, probe=reachable):
    """(command to exec, fixed notice or None)."""
    if env.get('INFRA_AGENT_TRACING', 'true') != 'true':
        return argv, None
    if not service_name(env) or not settings_module(env):
        return argv, NOTICE_INCOMPLETE
    if not _usable_endpoint(endpoint(env)) or not probe(endpoint(env)):
        return argv, NOTICE_UNREACHABLE
    return ['opentelemetry-instrument', sys.executable, __file__, '--instrumented', *argv], None


def _launch(argv):
    plan, notice = launch_plan(argv, os.environ)
    if notice:
        print(notice, file=sys.stderr)
    if plan is not argv:
        try:
            launcher = which(plan[0])
            if launcher:
                # Use the CLI for lifecycle setup, but do not auto-install
                # exporters or instrumentors: they would send everything they see.
                env = {k: v for k, v in os.environ.items() if not k.startswith('OTEL_')}
                env['OTEL_SERVICE_NAME'] = service_name(os.environ)
                env['OTEL_EXPORTER_OTLP_ENDPOINT'] = endpoint(os.environ)
                env['DJANGO_SETTINGS_MODULE'] = settings_module(os.environ)
                env.update({
                    'OTEL_TRACES_EXPORTER': 'none', 'OTEL_METRICS_EXPORTER': 'none', 'OTEL_LOGS_EXPORTER': 'none',
                    # No instrumentor runs before _install, which replaces propagation entirely.
                    'OTEL_PROPAGATORS': 'none',
                    'OTEL_PYTHON_DISABLED_INSTRUMENTATIONS': ','.join(
                        ep.name for ep in entry_points(group='opentelemetry_instrumentor')
                    ),
                })
                if argv[0] == 'celery':
                    # Patch before the SDK or application imports network primitives.
                    env['OTEL_PYTHON_AUTO_INSTRUMENTATION_EXPERIMENTAL_GEVENT_PATCH'] = 'patch_all'
                os.execve(launcher, plan, env)
        except Exception:
            pass  # Exception text can contain configured values.
        print(NOTICE_UNAVAILABLE, file=sys.stderr)
    os.execvp(argv[0], argv)


def _install(command):
    from opentelemetry.context import Context
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.metrics import NoOpMeterProvider
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.propagators.textmap import TextMapPropagator, default_getter, default_setter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON
    from opentelemetry.trace import SpanContext, Status, set_span_in_context
    from requests import Session

    # These two import the library they trace. ads has an image of its own without Celery and psycopg 3.
    if command == 'celery':
        from opentelemetry.instrumentation.celery import CeleryInstrumentor
    try:
        from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    except ImportError:
        PsycopgInstrumentor = None

    from request_start import EXCLUDED_URLS, describe_span, request_events

    # SDK errors name the endpoint; export failures are dropped silently.
    sdk_log = logging.getLogger('opentelemetry')
    sdk_log.setLevel(logging.CRITICAL)
    sdk_log.propagate = False
    sdk_log.addHandler(logging.NullHandler())

    class NoPropagation(TextMapPropagator):
        """Ignore incoming trace context and add no outbound trace headers.

        An empty CompositePropagator is not equivalent: its extract() returns None, which
        the Django/WSGI instrumentation attaches as the current context, so the next
        context lookup raises and every request fails with a 500.
        """

        def extract(self, carrier, context=None, getter=default_getter):
            return context if context is not None else Context()

        def inject(self, carrier, context=None, setter=default_setter):
            return None

        @property
        def fields(self):
            return set()

    set_global_textmap(NoPropagation())

    agent = os.environ['OTEL_EXPORTER_OTLP_ENDPOINT'].rstrip('/')
    # infra-agent knows the Docker stack: with the role it labels traces like the container's logs, e.g. shop/server.
    resource = Resource({'service.name': os.environ['OTEL_SERVICE_NAME'],
                         'infra.role': 'worker' if command == 'celery' else 'server'})
    traces = TracerProvider(resource=resource, sampler=ALWAYS_ON)
    logs = LoggerProvider(resource=resource)
    providers = dict(tracer_provider=traces, meter_provider=NoOpMeterProvider())
    master_pid = os.getpid()

    def clean_context(context):
        if context is not None:
            return SpanContext(context.trace_id, context.span_id, context.is_remote, context.trace_flags)
        return None

    class DescribingProcessor(SpanProcessor):
        def __init__(self, batch):
            self.batch = batch

        def on_end(self, span):
            try:  # Runs inside span.end() in the application's thread.
                scope = span.instrumentation_scope
                described = describe_span(scope.name if scope else '', dict(span.attributes or {}),
                                          [(e.name, dict(e.attributes or {})) for e in span.events])
                if described is None:
                    return
                name, safe = described
                self.batch.on_end(ReadableSpan(
                    name=name, context=clean_context(span.context),
                    parent=clean_context(span.parent), resource=resource, attributes=safe, kind=span.kind,
                    status=Status(span.status.status_code), start_time=span.start_time,
                    end_time=span.end_time, instrumentation_scope=scope,
                ))
            except Exception:
                pass

        def shutdown(self):
            self.batch.shutdown()

        def force_flush(self, timeout_millis=30000):
            return self.batch.force_flush(timeout_millis)

    class LocalSession(Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False  # No ambient proxy or .netrc credentials.

        def post(self, url, **kwargs):
            return super().post(url, allow_redirects=False, **kwargs)

    def attach_exporters():
        try:
            batch = dict(max_queue_size=256, max_export_batch_size=64,
                         schedule_delay_millis=100, export_timeout_millis=1000)
            traces.add_span_processor(DescribingProcessor(BatchSpanProcessor(
                OTLPSpanExporter(endpoint=f'{agent}/v1/traces', timeout=1, session=LocalSession(),
                                 compression=Compression.NoCompression), **batch,
            )))
            if command == 'gunicorn':
                logs.add_log_record_processor(BatchLogRecordProcessor(
                    OTLPLogExporter(endpoint=f'{agent}/v1/logs', timeout=1, session=LocalSession(),
                                    compression=Compression.NoCompression), **batch,
                ))
        except Exception:
            print('infra-agent tracing exporters unavailable; continuing without telemetry', file=sys.stderr)

    def attach_in_worker():
        # Only direct children of the Gunicorn master are workers. A process the app forks
        # inherits (and the SDK re-arms) the worker's exporters; a second one would duplicate.
        if os.getppid() == master_pid:
            attach_exporters()

    # Gunicorn preloads the app in the master. Install hooks before preload;
    # create network sessions and background processors only in its workers.
    if command == 'gunicorn':
        os.register_at_fork(after_in_child=attach_in_worker)
    else:
        attach_exporters()

    RequestsInstrumentor().instrument(**providers)
    RedisInstrumentor().instrument(**providers)
    if PsycopgInstrumentor:
        PsycopgInstrumentor().instrument(**providers, capture_parameters=False, enable_commenter=False)
    if command == 'celery':
        CeleryInstrumentor().instrument(**providers)
    else:
        # Load the settings before the instrumentor, which replaces an unavailable module with empty settings: Gunicorn
        # should report its normal startup error. Load them through Django, never by importing the module: when something
        # reads the settings while they load, Django replaces the partial object only if it started the loading.
        from django.conf import settings
        settings.INSTALLED_APPS
        logger = logs.get_logger('infra.request')

        def emit(span, attrs):
            try:
                logger.emit(timestamp=time.time_ns(), context=set_span_in_context(span, Context()),
                            body=attrs['infra.event'], attributes=attrs, event_name=attrs['infra.event'])
            except Exception:
                pass

        start, finish = request_events(emit)
        DjangoInstrumentor().instrument(**providers, request_hook=start, response_hook=finish,
                                        excluded_urls=EXCLUDED_URLS, is_sql_commentor_enabled=False)


def _run_instrumented(argv):
    executable = which(argv[0])
    if not executable:
        raise SystemExit('application executable not found')
    sys.path.insert(0, str(Path.cwd()))
    sys.argv = [executable, *argv[1:]]
    server = None
    if argv[0] == 'gunicorn':
        from gunicorn.app.wsgiapp import WSGIApplication

        # Gunicorn resolves config, GUNICORN_CMD_ARGS and CLI overrides in its
        # constructor. Run that same instance so Python config is executed once.
        # The WSGI app itself hasn't been loaded (even with --preload).
        server = WSGIApplication('%(prog)s [OPTIONS] [APP_MODULE]')
        worker = server.cfg.settings['worker_class'].get()
        if not isinstance(worker, str) or worker not in _SUPPORTED_WORKERS:
            print(NOTICE_WORKER, file=sys.stderr)
            return server.run()
    try:
        _install(argv[0])
    except Exception:
        print('infra-agent tracing instrumentation unavailable; continuing application startup', file=sys.stderr)
    # Both servers keep PID 1 and receive signals directly.
    if server is not None:
        return server.run()
    runpy.run_path(executable, run_name='__main__')


if __name__ == '__main__':
    if sys.argv[1] == '--instrumented':
        _run_instrumented(sys.argv[2:])
    else:
        _launch(sys.argv[1:])
