"""Fake authenticated OTLP/HTTP receiver. Records decoded, synthetic telemetry in memory."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

TOKEN = os.environ['SINK_TOKEN']
MAX_BODY = 1024 * 1024
HANG = os.environ.get('SINK_HANG') == '1'  # Accept telemetry connections but never answer.
records, rejected, dep, lock = [], [], [], threading.Lock()


def value(v):
    kind = v.WhichOneof('value')
    return getattr(v, kind) if kind else None


def attributes(kvs):
    return {kv.key: value(kv.value) for kv in kvs}


def decode_traces(body):
    request = ExportTraceServiceRequest()
    request.ParseFromString(body)
    for rs in request.resource_spans:
        service = attributes(rs.resource.attributes).get('service.name')
        resource_keys = sorted(attributes(rs.resource.attributes))
        for ss in rs.scope_spans:
            for span in ss.spans:
                yield {'kind': 'span', 'service': service, 'resource_keys': resource_keys,
                       'scope': ss.scope.name, 'name': span.name,
                       'trace_id': span.trace_id.hex(), 'span_id': span.span_id.hex(),
                       'parent': span.parent_span_id.hex(), 'attrs': attributes(span.attributes)}


def decode_logs(body):
    request = ExportLogsServiceRequest()
    request.ParseFromString(body)
    for rl in request.resource_logs:
        service = attributes(rl.resource.attributes).get('service.name')
        resource_keys = sorted(attributes(rl.resource.attributes))
        for sl in rl.scope_logs:
            for record in sl.log_records:
                yield {'kind': 'log', 'service': service, 'resource_keys': resource_keys,
                       'trace_id': record.trace_id.hex(),
                       'time_unix_nano': record.time_unix_nano, 'attrs': attributes(record.attributes)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b'', content_type='application/x-protobuf'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/dep':
            with lock:  # Which trace headers did an outbound application call carry?
                dep.append({'traceparent': 'traceparent' in self.headers,
                            'tracestate': 'tracestate' in self.headers})
            self.reply(200, b'ok', 'text/plain')
        elif self.path == '/_dump':
            with lock:
                self.reply(200, json.dumps({'records': records, 'rejected': rejected, 'dep': dep}).encode(),
                           'application/json')
        else:
            self.reply(404)

    def do_POST(self):
        decoders = {'/v1/traces': decode_traces, '/v1/logs': decode_logs}
        if HANG and self.path in decoders:
            time.sleep(30)
            return
        length = int(self.headers.get('Content-Length', '0'))
        if self.path not in decoders or length > MAX_BODY:
            return self.reply(400)
        body = self.rfile.read(length)
        if self.headers.get('Authorization') != f'Bearer {TOKEN}':
            with lock:
                rejected.append('unauthorized')
            return self.reply(401)
        if self.headers.get('Content-Encoding', 'identity') != 'identity':
            with lock:
                rejected.append('compressed')
            return self.reply(400)
        try:
            decoded = list(decoders[self.path](body))
        except Exception:
            return self.reply(400)
        with lock:
            records.extend(decoded)
        self.reply(200)


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 4318), Handler).serve_forever()
