"""What leaves the application about a request and its steps, in readable form.

Kept: route templates, SQL without its values, the site and path of outgoing calls, task names,
and the type, message and place of an error. Never sent: query strings, headers, cookies, bodies,
SQL parameters. infra-agent masks credentials again. Imports no OpenTelemetry.
Telemetry problems are dropped here and never reach the application.
"""
import re
from urllib.parse import urlsplit
from uuid import uuid4


# Match the probe path itself, not a health-like string in a query.
EXCLUDED_URLS = r"^(?:https?://[^/?#]+)?/(?:healthcheck|ping)/(?:\?.*)?$"

_METHODS = {'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'}
_SCOPE = 'opentelemetry.instrumentation.'
MAX_NAME, MAX_ROUTE, MAX_SQL, MAX_MESSAGE = 200, 200, 1000, 500
_MAX_INPUT = 8000


def _cut(text, limit):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _group_end(pattern, start):
    """Index after the parenthesis that closes the one at start."""
    depth, i, in_class = 0, start, False
    while i < len(pattern):
        c = pattern[i]
        if c == '\\':
            i += 1
        elif in_class:
            in_class = c != ']'
        elif c == '[':
            in_class = True
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return len(pattern)


def route_template(route):
    """'/ships/{pk}/' for both Django path() and regex routes, such as those of REST framework routers."""
    out, i = [], 0
    while i < len(route):
        c = route[i]
        if c == '(':
            end = _group_end(route, i)
            name = re.match(r'\(\?P<(\w+)>', route[i:end])
            out.append('{%s}' % (name[1] if name else 'arg'))
            i = end
            while i < len(route) and route[i] in '?*+':
                i += 1
        elif c == '<' and '>' in route[i:]:
            end = route.index('>', i)
            out.append('{%s}' % route[i + 1:end].rpartition(':')[2])
            i = end + 1
        elif c == '\\' and i + 1 < len(route):
            if route[i + 1] not in 'AZbB':
                out.append(route[i + 1])
            i += 2
        else:
            if c not in '^$?':  # '/?' is an optional slash.
                out.append(c)
            i += 1
    return _cut('/' + ''.join(out).lstrip('/'), MAX_ROUTE)


def request_attributes(request, event, request_id):
    from django.urls import Resolver404, resolve

    try:
        match = request.resolver_match or resolve(request.path_info, urlconf=getattr(request, 'urlconf', None))
        route = 'unknown' if match.route is None or len(match.route) > 1000 else route_template(match.route)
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


_LITERAL = re.compile(r"""'(?:[^']|'')*'|(?<![\w."$%])-?\d+(?:\.\d+)?(?![\w"])""")
_LIST = re.compile(r'((?:%s|\?)(?:::\w+)?)(?:\s*,\s*(?:%s|\?)(?:::\w+)?){3,}')
_VERB = re.compile(r'^\W*(\w+)')
_TABLE = re.compile(r'\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+(?:ONLY\s+)?(?:"?\w+"?\.)?"?(\w+)"?', re.I)


def _sql(statement):
    """(name, text): the values written into the statement become ?, and long value lists are shortened."""
    text = _LIST.sub(r'\1, …', _LITERAL.sub('?', str(statement)[:_MAX_INPUT]))
    verb, table = _VERB.search(text), _TABLE.search(text)
    name = ' '.join(filter(None, (verb and verb[1].upper(), table and table[1])))
    return name or 'query', _cut(text, MAX_SQL)


def _path(path):
    """A segment too long to be a name is an opaque value, which can be a key."""
    return _cut('/'.join('{id}' if len(s) > 40 else s for s in path.split('/')), MAX_ROUTE)


_FRAME = re.compile(r'^\s+File "([^"]+)", line (\d+), in (\S+)', re.M)
_LIBRARY = re.compile(r'/(?:site-packages|dist-packages|lib/python[\d.]+)/|^<')
_ROOT = re.compile(r'^(?:/usr/src/app|/home/[^/]+)/')


def _error(events):
    """The last recorded exception and the last application frame that led to it."""
    for name, attrs in reversed(events):
        if name != 'exception':
            continue
        found = {'exception.type': _cut(attrs.get('exception.type', ''), 128),
                 'exception.message': _cut(attrs.get('exception.message', ''), MAX_MESSAGE)}
        frames = [f for f in _FRAME.findall(str(attrs.get('exception.stacktrace', ''))) if not _LIBRARY.search(f[0])]
        if frames:
            path, line, function = frames[-1]
            found |= {'code.file.path': _cut(_ROOT.sub('', path), 160), 'code.line.number': int(line),
                      'code.function.name': _cut(function, 100)}
        return {k: v for k, v in found.items() if v != ''}
    return {}


def describe_span(scope, attrs, events=()):
    """(name, attributes) to export for a finished span, or None to drop it.

    events is a sequence of (name, attributes). Anything not named here stays in the application.
    """
    if not scope.startswith(_SCOPE):
        return None
    kind, safe = scope[len(_SCOPE):], {}
    status = attrs.get('http.response.status_code', attrs.get('http.status_code'))
    if type(status) is int and 100 <= status <= 599:
        safe['http.response.status_code'] = status
    method = attrs.get('http.request.method', attrs.get('http.method'))
    if method in _METHODS:
        safe['http.request.method'] = method
    statement = attrs.get('db.query.text', attrs.get('db.statement', ''))

    if kind == 'django':
        route = attrs.get('infra.route_template')
        safe['http.route'] = route if isinstance(route, str) and route else 'unknown'
        request_id = attrs.get('infra.request_id')
        if isinstance(request_id, str) and re.fullmatch(r'[0-9a-f]{32}', request_id):
            safe['infra.request_id'] = request_id
        name = f'{safe.get("http.request.method", "HTTP")} {safe["http.route"]}'
    elif kind == 'requests':
        url = urlsplit(str(attrs.get('url.full', attrs.get('http.url', '')))[:_MAX_INPUT])
        if url.hostname:
            safe |= {'server.address': _cut(url.hostname, 253), 'url.path': _path(url.path or '/')}
        name = f'{safe.get("http.request.method", "HTTP")} {safe.get("server.address", "unknown")}'
    elif kind == 'psycopg':
        name, text = _sql(statement)
        safe |= {'db.system.name': 'postgresql'} | ({'db.query.text': text} if text else {})
    elif kind == 'redis':
        # The instrumentation has already replaced every argument with ?.
        text = _cut(str(statement)[:_MAX_INPUT], MAX_SQL)
        name = f'redis {text.split(" ", 1)[0]}' if text else 'redis'
        safe |= {'db.system.name': 'redis'} | ({'db.query.text': text} if text else {})
    elif kind == 'celery':
        task = attrs.get('celery.task_name')
        if isinstance(task, str) and task:
            safe['celery.task'] = _cut(task, MAX_NAME)
        verb = 'celery send' if attrs.get('celery.action') == 'apply_async' else 'celery'
        name = f'{verb} {safe.get("celery.task", "task")}'
    else:
        return None
    return _cut(name, MAX_NAME), safe | _error(list(events))
