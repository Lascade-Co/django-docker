"""Request evidence from Django hooks, independent of whether the span ends.

Only a route template, method, status code, event name and a random request ID
leave this module: never a URL, query, header, body or SQL. Imports no OpenTelemetry.
Telemetry problems are dropped here and never reach the application.
"""
import re
from uuid import uuid4


# Match the probe path itself, not a health-like string in a query.
EXCLUDED_URLS = r"^(?:https?://[^/?#]+)?/(?:healthcheck|ping)/(?:\?.*)?$"

_METHODS = {'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'}
_DJANGO_SCOPE = 'opentelemetry.instrumentation.django'
# Closed span names by instrumentation scope; anything else is never exported.
SPAN_NAMES = {
    _DJANGO_SCOPE: 'django.request',
    'opentelemetry.instrumentation.requests': 'requests.request',
    'opentelemetry.instrumentation.psycopg': 'psycopg.query',
    'opentelemetry.instrumentation.redis': 'redis.command',
    'opentelemetry.instrumentation.celery': 'celery.task',
}


def request_attributes(request, event, request_id):
    from django.urls import Resolver404, resolve

    try:
        match = request.resolver_match or resolve(request.path_info, urlconf=getattr(request, 'urlconf', None))
        template = match.route
        route = (template or '/') if template is not None and len(template) <= 256 else 'unknown'
    except Resolver404:
        route = 'unknown'
    return {
        'http.route': route,
        'http.request.method': request.method if request.method in _METHODS else '_OTHER',
        'infra.event': event,
        'infra.request_id': request_id,
    }


def request_events(emit):
    """Return Django instrumentor (request_hook, response_hook) calling emit(span, attrs)."""

    def start(span, request):
        try:
            if not span.get_span_context().is_valid:
                return
            attrs = request_attributes(request, 'request.start', uuid4().hex)
            request._infra_request_evidence = attrs
            span.set_attribute('infra.route_template', attrs['http.route'])
            span.set_attribute('infra.request_id', attrs['infra.request_id'])
            emit(span, attrs)
        except Exception:
            pass  # Telemetry must never fail a request.

    def finish(span, request, response):
        try:
            attrs = getattr(request, '_infra_request_evidence', None)
            if attrs is not None:
                emit(span, {**attrs, 'infra.event': 'request.finish',
                            'http.response.status_code': response.status_code})
        except Exception:
            pass

    return start, finish


def redact_span_attributes(scope, attrs):
    """Allowlisted export attributes for a finished span, or None to drop the span."""
    if scope not in SPAN_NAMES:
        return None
    safe = {}
    status = attrs.get('http.response.status_code', attrs.get('http.status_code'))
    if type(status) is int and 100 <= status <= 599:
        safe['http.response.status_code'] = status
    if scope == _DJANGO_SCOPE:
        route = attrs.get('infra.route_template')
        safe['http.route'] = route if isinstance(route, str) and route else 'unknown'
        method = attrs.get('http.request.method', attrs.get('http.method'))
        if method in _METHODS:
            safe['http.request.method'] = method
        request_id = attrs.get('infra.request_id')
        if isinstance(request_id, str) and re.fullmatch(r'[0-9a-f]{32}', request_id):
            safe['infra.request_id'] = request_id
    return safe
