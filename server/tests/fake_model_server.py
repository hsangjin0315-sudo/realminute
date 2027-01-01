from __future__ import annotations

import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _tool_results(body: dict) -> list[str]:
    results = []
    for item in body.get("input", []):
        if str(item.get("type", "")).endswith("_call_output"):
            results.append(json.dumps(item.get("output"), ensure_ascii=False))
    for message in body.get("messages", []):
        if message.get("role") == "tool":
            results.append(json.dumps(message.get("content"), ensure_ascii=False))
        content = message.get("content")
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                results.append(json.dumps(part.get("content"), ensure_ascii=False))
    return results


class FakeModel:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.plan: list[dict] = []
        self.text = "done"
        self._ids = itertools.count(1)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                self._json({"data": []})

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if "count_tokens" in self.path:
                    return self._json({"input_tokens": 1})
                owner.requests.append(body)
                if "/messages" in self.path:
                    return owner._anthropic(self, body)
                if "/responses" in self.path:
                    return owner._responses(self, body)
                return owner._chat(self, body)

            def _json(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def sse(self, events):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for name, data in events:
                    head = f"event: {name}\n" if name else ""
                    text = data if isinstance(data, str) else json.dumps(data)
                    self.wfile.write(f"{head}data: {text}\n\n".encode())
                self.wfile.flush()
                self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reset(self, plan=()) -> None:
        self.requests = []
        self.plan = list(plan)

    def sent(self) -> str:
        return json.dumps(self.requests, ensure_ascii=False)

    def tool_results(self) -> list[str]:
        return max((_tool_results(body) for body in self.requests), key=len, default=[])

    def _next_call(self, done: int):
        return self.plan[done] if done < len(self.plan) else None

    def _anthropic(self, handler, body):
        done = sum(
            1 for message in body["messages"] if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "tool_result"
        )
        call = self._next_call(done) if body.get("tools") else None
        number = next(self._ids)
        if call:
            block = {"type": "tool_use", "id": f"toolu_{number}", "name": call["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(call["input"])}
            stop = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "done"}
            stop = "end_turn"
        message = {"id": f"msg_{number}", "type": "message", "role": "assistant",
                   "model": body.get("model"), "content": [], "stop_reason": None,
                   "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        events = [
            ("message_start", {"type": "message_start", "message": message}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": block}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 1},
                               "delta": {"stop_reason": stop, "stop_sequence": None}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        if body.get("stream"):
            return handler.sse(events)
        message.update(
            content=[dict(block, input=call["input"]) if call else {"type": "text", "text": "done"}],
            stop_reason=stop,
        )
        return handler._json(message)

    def _responses(self, handler, body):
        done = sum(1 for item in body.get("input", [])
                   if str(item.get("type", "")).endswith("_call_output"))
        call = self._next_call(done)
        number = next(self._ids)
        if call:
            freeform = isinstance(call["input"], str)
            item = {"type": "custom_tool_call" if freeform else "function_call", "id": f"ctc_{number}",
                    "call_id": f"call_{number}", "name": call["name"], "status": "completed",
                    **({"input": call["input"]} if freeform else {"arguments": json.dumps(call["input"])})}
        else:
            item = {"type": "message", "id": f"m_{number}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "done", "annotations": []}]}
        response = {
            "id": f"resp_{number}", "object": "response", "status": "completed", "output": [item],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        }
        return handler.sse([
            ("response.created", {"type": "response.created",
                                  "response": dict(response, status="in_progress", output=[])}),
            ("response.output_item.added",
             {"type": "response.output_item.added", "output_index": 0, "item": item}),
            ("response.output_item.done",
             {"type": "response.output_item.done", "output_index": 0, "item": item}),
            ("response.completed", {"type": "response.completed", "response": response}),
        ])

    def _chat(self, handler, body):
        done = sum(1 for message in body.get("messages", []) if message.get("role") == "tool")
        call = self._next_call(done) if body.get("tools") else None
        number = next(self._ids)
        base = {"id": f"c{number}", "object": "chat.completion.chunk", "created": 0,
                "model": body.get("model")}
        if call:
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": f"call_{number}", "type": "function",
                "function": {"name": call["name"], "arguments": json.dumps(call["input"])}}]}
            end = "tool_calls"
        else:
            delta, end = {"role": "assistant", "content": self.text}, "stop"
        return handler.sse([
            (None, dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}])),
            (None, dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": end}])),
            (None, "[DONE]"),
        ])
