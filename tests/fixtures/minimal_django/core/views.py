import os
import time

import requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse


def item(request, pk):
    assert settings.LATE_SETTING
    if os.environ['DEP_URL']:  # An instrumented dependency inside the request trace.
        requests.get(os.environ['DEP_URL'], timeout=2).raise_for_status()
    return JsonResponse({'pid': os.getpid()})


def fork(request):
    # An application that forks inside a worker (for example multiprocessing).
    pid = os.fork()
    if pid == 0:
        try:
            requests.get(os.environ['DEP_URL'], timeout=2)
            time.sleep(0.8)  # Let inherited batch exporters flush before leaving.
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
    return HttpResponse('forked')


def hold(request):
    time.sleep(120)  # The smoke test kills the container while this is running.
    return HttpResponse('late')


def ok(request):
    return HttpResponse('ok')
