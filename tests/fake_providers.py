"""Scripted OpenAI-compatible Chat Completions service."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fakes import SERVER_POLL_INTERVAL, send_json


def _sse(handler, events, content_type="text/event-stream"):
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.end_headers()
    for name, payload in events:
        line = f"event: {name}\n" if name else ""
        handler.wfile.write(f"{line}data: {payload if isinstance(payload, str) else json.dumps(payload)}\n\n".encode())
    handler.wfile.flush()


class _Server:
    def __init__(self, respond):
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.paths: list[str] = []
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                srv.requests.append(body)
                srv.headers.append({k.lower(): v for k, v in self.headers.items()})
                srv.paths.append(self.path)
                respond(self, len(srv.requests) - 1, body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL},
                         daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeChat(_Server):
    """Each script entry is a dict {"content": str, "tool_calls": [(name, args[, extra])], "reasoning": str,
    "reasoning_details": list}, ("error", status, payload), ("json", entry), or a callable taking the request body."""

    def __init__(self, script, usage=None):
        self.script = list(script)

        def respond(handler, k, body):
            entry = self.script[k] if k < len(self.script) else {"content": "script exhausted"}
            if callable(entry):
                entry = entry(body)
            if isinstance(entry, tuple) and entry and entry[0] == "error":
                send_json(handler, entry[1], entry[2], entry[3] if len(entry) > 3 else None)
                return
            if isinstance(entry, tuple) and entry and entry[0] == "raw":
                data = entry[2].encode("utf-8") if isinstance(entry[2], str) else entry[2]
                handler.send_response(entry[1])
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(data)))
                handler.end_headers()
                handler.wfile.write(data)
                return
            u = usage(body) if callable(usage) else dict(usage) if usage is not None else {
                "prompt_tokens": 1000 + k, "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 800}, "completion_tokens_details": {"reasoning_tokens": 5},
            }
            if isinstance(entry, tuple) and entry[0] == "json":
                e = entry[1]
                msg = {"role": "assistant", "content": e.get("content")}
                if "refusal" in e:
                    msg["refusal"] = e["refusal"]
                if e.get("tool_calls"):
                    msg["tool_calls"] = [{"id": f"call_{k}_{n}", "type": "function",
                                          "function": {"name": t[0], "arguments": json.dumps(t[1])},
                                          **(t[2] if len(t) > 2 else {})}
                                         for n, t in enumerate(e["tool_calls"])]
                send_json(handler, 200, {"model": body["model"], "usage": u, "choices": [
                    {"index": 0, "message": msg, "finish_reason": "tool_calls" if e.get("tool_calls") else "stop"}]})
                return
            chunks = []
            if entry.get("reasoning"):
                chunks.append({"choices": [{"index": 0, "delta": {"reasoning_content": entry["reasoning"]}}]})
            if entry.get("reasoning_details"):
                chunks.append({"choices": [{"index": 0, "delta": {"reasoning_details": entry["reasoning_details"]}}]})
            if entry.get("content"):
                chunks.append({"choices": [{"index": 0, "delta": {"role": "assistant", "content": entry["content"]}}]})
            for n, t in enumerate(entry.get("tool_calls") or []):
                name, args = t[0], t[1]
                extra = t[2] if len(t) > 2 else {}
                raw = json.dumps(args)
                chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [
                    {"index": n, "id": f"call_{k}_{n}", "type": "function",
                     "function": {"name": name, "arguments": raw[:5]}, **extra}]}}]})
                chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [
                    {"index": n, "function": {"arguments": raw[5:]}}]}}]})
            finish = entry.get("finish_reason", "stop")
            chunks.append({"choices": [{"index": 0, "delta": {},
                                        "finish_reason": "tool_calls" if entry.get("tool_calls") else finish}]})
            chunks.append({"choices": [], "usage": u, "model": body["model"]})
            _sse(handler, [(None, c) for c in chunks] + [(None, "[DONE]")])

        super().__init__(respond)
