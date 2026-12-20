# Mirrors the shared stack's worker model: preloaded gthread workers that recycle.
import os

bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
workers = 2
worker_class = os.getenv('FIXTURE_WORKER_CLASS', 'gthread')
threads = 4
preload_app = True
max_requests = 10
max_requests_jitter = 0
timeout = 60
graceful_timeout = 2
errorlog = '-'
loglevel = 'warning'
