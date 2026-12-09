"""One direction of a relayed connection goes silent (pair-8a5): both peers must notice, reconnect, and deliver every
message exactly once.

Usage: python3 -I server/tests/one_way_stall.py server/target/release/pair
Runs its own transit relay (also the HTTP CONNECT proxy pair uses, so transit is relay-only) and, mid-pairing, stops
passing one direction of the connection while the other keeps working, as the public relay sometimes does. Uses the
public mailbox unless PAIR_RELAY points at a local one. Takes a minute or two: real timings, no PAIR_TEST_FAST.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from peers import Peer, code_of  # noqa: E402


class Relay:
    """A transit relay behind an HTTP CONNECT front: pairs connections by token, then copies bytes. `mute()` stops
    one direction of the pairs made so far; later pairs (the reconnect) work normally."""

    def __init__(self):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen()
        self.port = self.s.getsockname()[1]
        self.waiting, self.pairs, self.lock = {}, [], threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            c, _ = self.s.accept()
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    @staticmethod
    def _line(c, end):
        b = b""
        while not b.endswith(end):
            d = c.recv(1)
            if not d:
                raise EOFError
            b += d
        return b

    def _handle(self, c):
        try:
            self._line(c, b"\r\n\r\n")  # CONNECT whatever HTTP/1.1 ...
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            token = self._line(c, b"\n").split()[2]  # please relay <token> for side <side>
        except (EOFError, IndexError, OSError):
            c.close()
            return
        with self.lock:
            other = self.waiting.pop(token, None)
            if other is None:
                self.waiting[token] = c
                return
            pair = {"muted": False}
            self.pairs.append(pair)
        for s in (other, c):
            s.sendall(b"ok\n")
        threading.Thread(target=self._pipe, args=(other, c, pair, False), daemon=True).start()
        threading.Thread(target=self._pipe, args=(c, other, pair, True), daemon=True).start()

    @staticmethod
    def _pipe(a, b, pair, mutable):
        try:
            while d := a.recv(65536):
                if not (mutable and pair["muted"]):
                    b.sendall(d)  # muted: swallowed, like the public relay's dead direction
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def mute(self):
        with self.lock:
            for p in self.pairs:
                p["muted"] = True
            n = len(self.pairs)
        return n


def messages(peer):
    """Every message event in this peer's inbox so far."""
    try:
        lines = open(peer.inbox, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return []
    return [e["content"] for e in map(json.loads, lines) if e["meta"]["kind"] == "message"]


relay = Relay()
env = dict(os.environ, PAIR_TRANSIT_PROXY=f"http://127.0.0.1:{relay.port}", PAIR_TRANSIT_RELAY="tcp://relay.test:4001")
a = Peer("A", dict(env, PAIR_DATA=tempfile.mkdtemp(), CLAUDE_CODE_SESSION_ID="stall-A"))
b = Peer("B", dict(env, PAIR_DATA=tempfile.mkdtemp(), CLAUDE_CODE_SESSION_ID="stall-B"))
code = code_of(a.tool("pair_start", name="Alice")[0])
b.tool("pair_join", code=code, name="Bob")
a.event("pair_request")
assert "Paired" in a.tool("pair_accept")[0]
assert b.event("paired")["meta"]["via"] == "relay"
assert a.tool("send_to_peer", text="before the break")[0].startswith("delivered")
b.event("message")

assert relay.mute() == 1, "one relayed connection"
t0 = time.time()
# One of these crosses the dead direction (lost, so it must be sent again), the other the live one (it arrives, but
# its confirmation is lost, so it is sent again and must not be shown twice).
a.tool("send_to_peer", text="from Alice after the break")
b.tool("send_to_peer", text="from Bob after the break")
want = {"A": "from Bob after the break", "B": "from Alice after the break"}
while time.time() - t0 < 150 and not all(want[p.label] in messages(p) for p in (a, b)):
    time.sleep(0.5)
took = time.time() - t0
for p in (a, b):
    got = messages(p)
    print(f"  {p.label} messages: {got}")
    assert want[p.label] in got, f"{p.label} never got {want[p.label]!r} ({took:.0f}s)"
time.sleep(5)  # anything resent late shows up now
for p in (a, b):
    assert messages(p).count(want[p.label]) == 1, f"{p.label} got {want[p.label]!r} twice: {messages(p)}"
assert len(relay.pairs) >= 2, "reconnected through the relay"
print(f"both delivered exactly once, {took:.0f}s after the break")
for p in (a, b):
    p.p.stdin.close()
print("PASS")
