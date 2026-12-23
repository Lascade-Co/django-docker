# syntax=docker/dockerfile:1.9
FROM python:3.12-alpine AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000 \
    WSGI_MODULE=core.wsgi:application \
    WAIT_FOR_DB=true \
    RUN_MIGRATIONS=false \
    COLLECTSTATIC=false \
    GUNICORN_LOGS_FOLDER=/var/log/gunicorn/ \
    MEDIA_ROOT=/var/www/django/media \
    STATIC_ROOT=/var/www/django/static

# Runtime libs only (keep this lean)
RUN apk add --no-cache bash ca-certificates tzdata postgresql-libs curl postgresql-client postgis gdal

# Common scripts (bash entrypoint + Python DB wait)
COPY scripts/wait-for-db.py /usr/local/bin/wait-for-db
COPY scripts/entrypoint.sh  /usr/local/bin/entrypoint
COPY scripts/health.sh  /usr/local/bin/health

RUN chmod +x /usr/local/bin/wait-for-db /usr/local/bin/entrypoint /usr/local/bin/health

# Non-root user
RUN adduser -S -u 10001 django

RUN mkdir -p  "${GUNICORN_LOGS_FOLDER}" "${MEDIA_ROOT}" "${STATIC_ROOT}"
RUN chown -R django "${GUNICORN_LOGS_FOLDER}" "${MEDIA_ROOT}" "${STATIC_ROOT}"

USER django

WORKDIR /usr/src/app
ENV PATH="$PATH:/usr/local/bin:/home/django/.local/bin"

# Keep this minimal: only deps ALL services share
COPY requirements.txt base-requirements.txt
# Many libs now publish musllinux wheels; prefer binaries to avoid compiles
RUN pip install --upgrade pip
RUN pip install --prefer-binary -r base-requirements.txt

# Tracing is on by default and needs no settings. It starts only when all of this holds; otherwise the plain command
# runs, after one fixed line:
#   - HOST is the service's name in infra, as every deploy already sets it
#   - infra-agent accepts traces on the server this container runs on, found through the container's default gateway.
#     It does once the service's traces are on in infra, so that is the switch; restart the app after changing it.
#   - DJANGO_SETTINGS_MODULE is set, or manage.py names it
#   - gunicorn worker_class is sync or gthread, or this is the Celery gevent worker
# INFRA_AGENT_TRACING=false turns it off for one app. OTEL_EXPORTER_OTLP_ENDPOINT overrides the agent's address.
# Copied after the pip layer so script edits do not rebuild the dependencies.
COPY scripts/otel_bootstrap.py scripts/request_start.py /usr/local/bin/

EXPOSE $PORT
ENTRYPOINT ["entrypoint"]
CMD ["run"]
