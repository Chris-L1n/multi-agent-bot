"""Collect only the model and effort from this invocation's official Codex OTLP events."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading


class RuntimeCapture:
    def __init__(self):
        self.endpoint = None
        self.records = {}

    def options(self):
        if not self.endpoint:
            return []
        keys = [f'otel.exporter.otlp-http.endpoint="{self.endpoint}"', 'otel.exporter.otlp-http.protocol="json"',
                'otel.log_user_prompt=false', 'otel.log_agent_responses=false',
                'otel.log_guardian_assessments=false', 'otel.tool_result.max_bytes=0']
        return [value for key in keys for value in ("-c", key)]

    def observe(self, data):
        for resource in data.get("resourceLogs", []):
            for scope in resource.get("scopeLogs", []):
                for log in scope.get("logRecords", []):
                    fields = {a["key"]: a["value"].get("stringValue") for a in log.get("attributes", [])
                              if a.get("key") in ("event.name", "conversation.id", "model", "reasoning_effort")}
                    if fields.get("event.name") != "codex.conversation_starts":
                        continue
                    thread = fields.get("conversation.id")
                    if isinstance(thread, str) and len(thread) <= 80 and len(self.records) < 128:
                        self.records[thread] = (fields.get("model"), fields.get("reasoning_effort"))

    def enrich(self, result):
        # Never associate a child agent, another invocation, or an incomplete turn with this receipt.
        from .participants import identifier, EFFORT
        record = self.records.get(result.get("thread_id"))
        if record:
            if not result.get("actual_model"):
                result["actual_model"] = identifier(record[0])
                result["actual_model_source"] = "Codex 运行会话启动事件"
            if not result.get("actual_effort") and isinstance(record[1], str) and record[1] in EFFORT:
                result["actual_effort"] = record[1]
                result["actual_effort_source"] = "Codex 运行会话启动事件"


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass

    def do_POST(self):
        if (self.path != self.server.route or "Origin" in self.headers or
                self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]):
            return self.send_error(403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4 * 1024 * 1024 or "Transfer-Encoding" in self.headers:
                return self.send_error(413)
            body = json.loads(self.rfile.read(size))
            self.server.capture.observe(body)
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


@contextmanager
def capture_runtime():
    capture = RuntimeCapture()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    except OSError:
        # The proposal can still complete with whatever identity the JSONL stream provides.
        yield capture
        return
    with server:
        server.capture = capture
        server.route = "/logs/" + secrets.token_urlsafe(24)
        capture.endpoint = f"http://127.0.0.1:{server.server_port}{server.route}"
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        worker.start()
        try:
            yield capture
        finally:
            server.shutdown()
            worker.join()
