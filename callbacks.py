"""Loopback-only MeetStream callback adapter behind an operator-managed TLS proxy."""
import argparse
from datetime import datetime, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import connector
from transcript import Problem, load_json, normalize, valid_id

MAX_BODY = 32_768
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")


def matches(token, supplied):
    return isinstance(supplied, str) and supplied.isascii() and compare_digest(token, supplied)


def live_segment(payload, started, tokens):
    # Sentence delivery emits completed phrases. Use provider emission time
    # for a provisional offset relative to the approved meeting start.
    if payload.get("transcription_mode") != "sentence" or payload.get("end_of_turn") is False:
        return None
    emitted = datetime.fromisoformat(payload["timestamp"])
    if emitted.tzinfo is None:
        emitted = emitted.replace(tzinfo=timezone.utc)
    start = datetime.fromisoformat(started)
    excerpt = payload["transcript"]
    speaker = payload.get("speakerName") or "Unknown"
    if not isinstance(excerpt, str) or not isinstance(speaker, str):
        raise Problem("Invalid live transcript.")
    if not excerpt.strip():
        return None
    for token in tokens:
        excerpt = excerpt.replace(token, "[redacted]")
        speaker = speaker.replace(token, "[redacted]")
    turn, = normalize([{"transcript": excerpt, "speaker": speaker,
                        "start_time": (emitted - start).total_seconds()}])
    return {**turn, "timing": "provisional emission offset"}


class Bridge:
    def __init__(self, project, config, meeting, live_token, recall_token):
        if not all(TOKEN.fullmatch(t) for t in (live_token, recall_token)) or matches(live_token, recall_token):
            raise Problem("Use distinct URL-safe callback tokens of at least 32 characters.")
        self.project, self.config, self.meeting = valid_id(project), config, valid_id(meeting)
        approved, _ = connector.approvals(config, project)
        item = approved.get(meeting)
        if not item or item["kind"] != "bot":
            raise Problem("The bridge requires an approved bot.")
        self.bot, self.started = item["value"], item["started"]
        self.live_token, self.recall_token = live_token, recall_token
        self.queue = Queue(maxsize=64)

    def auth(self, target, authorization):
        if len(target) > 700:
            return None
        url = urlsplit(target)
        if url.scheme or url.netloc or url.fragment:
            return None
        if url.path == "/live":
            params = parse_qs(url.query, max_num_fields=1)
            if set(params) == {"token"} and matches(self.live_token, params["token"][0]):
                return "live"
        if url.path == "/recall" and not url.query and matches("Bearer " + self.recall_token, authorization):
            return "recall"
        return None

    def args(self, command, **kwargs):
        return argparse.Namespace(command=command, project=self.project, config=self.config, **kwargs)

    def receive(self, route, headers, payload):
        if not isinstance(payload, dict):
            raise Problem("Invalid callback.")
        if route == "live":
            if payload.get("bot_id") != self.bot:
                return 403, {"error": "Forbidden"}
            approved, _ = connector.approvals(self.config, self.project)
            item = approved.get(self.meeting)
            if not item or item["kind"] != "bot" or item["value"] != self.bot or item["started"] != self.started:
                return 403, {"error": "Forbidden"}
            turn = live_segment(payload, self.started, (self.live_token, self.recall_token))
            if turn:
                self.queue.put_nowait(turn)
            return 202, {"queued": turn is not None}
        if headers.get("X-Bot-ID") != self.bot:
            return 403, {"error": "Forbidden"}
        question = payload.get("question")
        if set(payload) != {"question"} or not isinstance(question, str) or not 1 <= len(question) <= 200:
            raise Problem("Supply a short recall question.")
        result = connector.run(self.args("ask", question=question), caller=(self.meeting, self.bot, self.started))
        return 200, {"answer": result["answer"][:600], "evidence": [
            {**item, "excerpt": item["excerpt"][:320]} for item in result["evidence"][:4]
        ]}

    def drain(self, first):
        batch = [first]
        while len(batch) < 64:
            try:
                batch.append(self.queue.get_nowait())
            except Empty:
                break
        approved, _ = connector.approvals(self.config, self.project)
        item = approved.get(self.meeting)
        if not item or item["kind"] != "bot" or item["value"] != self.bot or item["started"] != self.started:
            raise Problem("Bot approval changed.")
        return connector.run(self.args("sync", meetings=[self.meeting], live=True),
                             live_turns=batch, live_binding=(self.bot, self.started))

    def work(self):
        while True:
            first = self.queue.get()
            try:
                self.drain(first)
            except (Problem, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
                print("Live index update rejected or failed. Check the approved source and rebuild from completed transcript.",
                      file=sys.stderr)


def handler(bridge):
    class CallbackHandler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            # The live webhook secret is in the query string.
            pass

        def reply(self, code, value):
            body = json.dumps(value, ensure_ascii=True).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                if any(len(self.headers.get_all(name, [])) > 1 for name in ("Authorization", "X-Bot-ID")):
                    return self.reply(400, {"error": "Ambiguous callback headers"})
                route = bridge.auth(self.path, self.headers.get("Authorization"))
                if route is None:
                    return self.reply(401, {"error": "Unauthorized"})
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                    return self.reply(400, {"error": "Expected one content length"})
                if not re.fullmatch(r"[0-9]{1,8}", lengths[0]) or not 0 < int(lengths[0]) <= MAX_BODY:
                    return self.reply(413, {"error": "Invalid body length"})
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {"error": "Expected JSON"})
                size = int(lengths[0])
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise Problem("Truncated request.")
                code, value = bridge.receive(route, self.headers, load_json(raw))
            except PermissionError:
                code, value = 403, {"error": "Forbidden"}
            except (BlockingIOError, Full):
                code, value = 503, {"error": "Index busy"}
            except (Problem, OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                code, value = 400, {"error": "Callback could not be processed"}
            self.reply(code, value)

    return CallbackHandler


class QuietServer(HTTPServer):
    def handle_error(self, request, client_address):
        # Avoid tracebacks containing request or credential data.
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--meeting", required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        bridge = Bridge(args.project, args.config, args.meeting, os.getenv("GRAPHIFY_LIVE_TOKEN", ""),
                        os.getenv("GRAPHIFY_RECALL_TOKEN", ""))
        with QuietServer(("127.0.0.1", args.port), handler(bridge)) as server:
            Thread(target=bridge.work, daemon=True).start()
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except Problem as exc:
        print(exc, file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        print("Check callback port and approval configuration.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
