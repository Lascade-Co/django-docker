import os

from celery import Celery
from celery.signals import worker_ready

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')

# A file-based broker keeps the smoke test free of Redis or any external service.
os.makedirs('/tmp/celery-broker', exist_ok=True)
app = Celery('core', broker='filesystem://')
app.conf.update(
    broker_transport_options={
        'data_folder_in': '/tmp/celery-broker', 'data_folder_out': '/tmp/celery-broker',
    },
    worker_hijack_root_logger=False,
    broker_connection_retry_on_startup=True,
    task_ignore_result=True,
)


@app.task
def fetch_dependency():
    import requests

    requests.get(os.environ['DEP_URL'], timeout=2).raise_for_status()


@worker_ready.connect
def enqueue_once_ready(**kwargs):
    fetch_dependency.delay()
