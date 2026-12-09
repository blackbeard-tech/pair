"""Shared by the e2e tests: a `pair` MCP server driven over stdio, playing Claude Code and its human."""

import json
import os
import queue
import subprocess
import tempfile
import sys
import threading
import time

BIN = sys.argv[1]


class Peer:
    def __init__(self, label, env=None, client="t"):
        self.label, self.n = label, 0
        # Events go to <PAIR_DATA>/sessions/<session id>/inbox.jsonl (what the monitor, hooks and pair wait read).
        env = env or dict(os.environ, PAIR_DATA=tempfile.mkdtemp(), CLAUDE_CODE_SESSION_ID=f"test-{label}")
        if "PAIR_DATA" in env and "CLAUDE_CODE_SESSION_ID" in env:  # Codex passes neither: no inbox file
            self.inbox = os.path.join(env["PAIR_DATA"], "sessions", env["CLAUDE_CODE_SESSION_ID"], "inbox.jsonl")
        self.seen = 0
        self.answer = "accept"  # reply to elicitation dialogs (the human's yes/no)
        self.p = subprocess.Popen([BIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        self.q = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}}, "clientInfo": {"name": client}})
        assert r["capabilities"] == {"tools": {}}, r  # no channel, no permission relay

    def _read(self):
        for line in self.p.stdout:
            m = json.loads(line)
            if m.get("method") == "elicitation/create":  # play the human
                if self.answer == "decline-slow":
                    time.sleep(2)  # a person reading the dialog
                action = "decline" if self.answer.startswith("decline") else self.answer
                self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": m["id"],
                    "result": {"action": action, "content": {}}}) + "\n")
                self.p.stdin.flush()
                continue
            self.q.put(m)

    def rpc(self, method, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        while True:
            m = self.q.get(timeout=30)
            if m.get("id") == self.n:
                return m["result"]
            self.q.put(m)  # a notification raced the response; requeue

    def tool(self, tool, meta=None, **args):
        r = self.rpc("tools/call", {"name": tool, "arguments": args, **({"_meta": meta} if meta else {})})
        return r["content"][0]["text"], r["isError"]

    def event(self, kind, timeout=30):
        """The next event in this peer's inbox (skipping the hook probe); it must be `kind`.

        A `connection` notice is skipped unless asked for: magic-wormhole 0.8.1 can panic while a connection is set
        up ("socket must be IP"), and pair then retries on the reconnect codes, which takes up to a minute.
        So is `message_delivered` (a late msg_ok, for the pair pane), whose timing varies.
        """
        end = time.time() + timeout
        while time.time() < end:
            try:
                lines = open(self.inbox, encoding="utf-8").read().splitlines()
            except FileNotFoundError:
                lines = []
            for line in lines[self.seen:]:
                self.seen += 1
                e = json.loads(line)
                if e["meta"]["kind"] == "probe":
                    continue
                print(f"  {self.label} <- {e['meta']}: {e['content'][:80]!r}")
                if e["meta"]["kind"] == "connection" and kind != "connection":
                    end = max(end, time.time() + 90)  # a retry: give it time
                    continue
                if e["meta"]["kind"] == "message_delivered" and kind != "message_delivered":
                    continue
                assert e["meta"]["kind"] == kind, e
                return e
            time.sleep(0.1)
        raise TimeoutError(f"{self.label}: no {kind} event within {timeout}s")


def code_of(text):
    return text.split("Pairing code: ")[1].split()[0]
