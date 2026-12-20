"""Tiny HTTP client run inside the disposable network."""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import time
import urllib.error
import urllib.request


def get(url, headers=None, timeout=10):
    started = time.monotonic()
    request = urllib.request.Request(url, headers=headers or {})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
            return body, round(time.monotonic() - started, 3)
        except (ConnectionError, urllib.error.URLError) as error:
            # Gunicorn max_requests recycling can reset a connection it never read; urllib may wrap it.
            reset = isinstance(error, ConnectionError) or isinstance(error.reason, ConnectionError)
            if not reset or attempt == 3:
                raise


def items(base, count, concurrency):
    def one(i):
        body, elapsed = get(f'{base}/items/{712409 + i}/?user_id=synthetic-query',
                            {'X-Test': 'synthetic-header'})
        return {'pid': json.loads(body)['pid'], 'seconds': elapsed}

    with ThreadPoolExecutor(concurrency) as pool:
        print(json.dumps(list(pool.map(one, range(count)))))


if __name__ == '__main__':
    command, base = sys.argv[1], sys.argv[2]
    if command == 'items':
        items(base, int(sys.argv[3]), int(sys.argv[4]))
    elif command == 'probe':
        print(get(base + sys.argv[3])[0].decode())
    elif command == 'propagation':
        # Synthetic W3C trace context from a caller that is not ours.
        get(base + '/items/9/', {'traceparent': '00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01',
                                 'tracestate': 'synthetic=caller'})
    elif command == 'hold':
        get(base + '/hold/', timeout=150)
