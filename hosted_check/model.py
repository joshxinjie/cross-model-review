"""Stand-in for the Claude and OpenAI APIs. Turn 1 asks the CLI to run one command; the next turn gives a fixed answer.
Every request is logged, so check.py can read what the command printed. Nothing leaves this machine."""
import http.server
import json
import sys

PORT, COMMAND, LOG = int(sys.argv[1]), sys.argv[2], open(sys.argv[3], "a")
ANSWER = {"answer": "finished"}


def claude(body: dict) -> list[dict]:
    tools = [t.get("name") for t in body.get("tools", [])]
    results = [c for m in body["messages"] if isinstance(m["content"], list) for c in m["content"]
               if c.get("type") == "tool_result"]
    log(results)
    name, args = ("StructuredOutput", ANSWER) if results else ("Bash", {"command": COMMAND})
    if name in tools and len(results) < 2:
        block = {"type": "tool_use", "id": f"call{len(results)}", "name": name, "input": {}}
        delta, stop = {"type": "input_json_delta", "partial_json": json.dumps(args)}, "tool_use"
    else:
        block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "done"}, "end_turn"
    usage = {"input_tokens": 1, "output_tokens": 1}
    return [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "content": [],
                                                  "model": body["model"], "stop_reason": None, "stop_sequence": None,
                                                  "usage": usage}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"}]


def openai(body: dict) -> list[dict]:
    results = [i for i in body.get("input", []) if i.get("type") in ("function_call_output", "custom_tool_call_output")]
    log(results)
    if results:
        item = {"type": "message", "role": "assistant", "id": "m1",
                "content": [{"type": "output_text", "text": json.dumps(ANSWER)}]}
    else:
        item = {"type": "custom_tool_call", "id": "f1", "call_id": "c1", "name": "exec",
                "input": f"text(await tools.exec_command({{cmd:{json.dumps(COMMAND)},yield_time_ms:30000}}))"}
    usage = {"input_tokens": 1, "input_tokens_details": None, "output_tokens": 1, "output_tokens_details": None,
             "total_tokens": 2}
    return [{"type": "response.created", "response": {"id": "r"}}, {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": "r", "usage": usage}}]


def log(results: list[dict]) -> None:
    LOG.write(json.dumps([r.get("content") or r.get("output") for r in results]) + "\n")
    LOG.flush()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        path = self.path.split("?")[0]
        events = claude(body) if path.endswith("/messages") else openai(body) if path.endswith("/responses") else None
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if events else "application/json")
        self.end_headers()
        for e in events or []:
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
        if not events:
            self.wfile.write(b'{"input_tokens": 1}')


http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
