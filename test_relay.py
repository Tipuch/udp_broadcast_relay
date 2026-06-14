#!/usr/bin/env python3
"""
Tests for the UDP broadcast relay.

Real sockets on the loopback interface – no mocks. Each test points the relay's
peers and broadcast target at 127.0.0.1 so the packets it emits land back on its
own sockets, letting us assert real network behaviour.

Run: python -m unittest test_relay -v
"""

import json
import os
import select
import socket
import tempfile
import time
import unittest

import main


def free_port() -> int:
    """Grab an unused UDP port from the OS, then release it."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_readable(sock: socket.socket, timeout: float = 1.0) -> bool:
    """Poll for actual readability instead of sleeping a fixed time."""
    r, _, _ = select.select([sock], [], [], timeout)
    return bool(r)


def make_relay(**overrides) -> main.BroadcastRelay:
    cfg = {
        "listen_port": free_port(),
        "listen_address": "127.0.0.1",
        "destination_port": free_port(),
        "destination_addresses": ["127.0.0.1"],
        "broadcast_address": "127.0.0.1",
    }
    cfg.update(overrides)
    return main.BroadcastRelay(cfg)


class ForwardingTest(unittest.TestCase):
    """Local broadcast -> forwarded to peers on the relay channel."""

    def test_local_packet_forwarded_to_peer_channel(self):
        relay = make_relay()
        self.addCleanup(relay.close)

        # A local "game" sends a broadcast to the relay's listen port.
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        payload = b"GAME_DISCOVERY_BEACON"
        sender.sendto(payload, ("127.0.0.1", relay.listen_port))

        self.assertTrue(wait_readable(relay.listen_sock), "relay never saw packet")
        relay.handle_listen()

        # Peers == 127.0.0.1 at relay_port, which is the relay's own relay_sock,
        # so the forwarded copy lands right back on it.
        self.assertTrue(wait_readable(relay.relay_sock), "packet not forwarded")
        data, _ = relay.relay_sock.recvfrom(65535)
        self.assertEqual(data, payload)


class EchoSuppressionTest(unittest.TestCase):
    """A re-broadcast that loops back to our own listen socket is dropped."""

    def test_rebroadcast_echo_is_not_reforwarded(self):
        relay = make_relay()
        self.addCleanup(relay.close)

        # Simulate a packet arriving from a peer on the relay channel.
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(peer.close)
        payload = b"PEER_PACKET"
        peer.sendto(payload, ("127.0.0.1", relay.relay_port))

        self.assertTrue(wait_readable(relay.relay_sock))
        relay.handle_relay()  # re-broadcasts to 127.0.0.1:listen_port (own sock)

        # The re-broadcast loops back to listen_sock; handling it must NOT
        # forward it onward to peers (that would be the loop bug).
        self.assertTrue(wait_readable(relay.listen_sock), "echo did not loop back")
        relay.handle_listen()
        self.assertFalse(
            wait_readable(relay.relay_sock, timeout=0.3),
            "echo was wrongly re-forwarded to peers (loop!)",
        )

    def test_echo_consumed_once_genuine_duplicate_still_forwarded(self):
        relay = make_relay()
        self.addCleanup(relay.close)
        payload = b"IDENTICAL"

        # First: peer packet -> re-broadcast -> echo dropped.
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(peer.close)
        peer.sendto(payload, ("127.0.0.1", relay.relay_port))
        self.assertTrue(wait_readable(relay.relay_sock))
        relay.handle_relay()
        self.assertTrue(wait_readable(relay.listen_sock))
        relay.handle_listen()  # consumes the one echo
        self.assertFalse(wait_readable(relay.relay_sock, timeout=0.3))

        # Now a genuine local broadcast with identical bytes must be forwarded.
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        sender.sendto(payload, ("127.0.0.1", relay.listen_port))
        self.assertTrue(wait_readable(relay.listen_sock))
        relay.handle_listen()
        self.assertTrue(
            wait_readable(relay.relay_sock),
            "genuine duplicate after the echo was wrongly suppressed",
        )


class EchoCacheUnitTest(unittest.TestCase):
    """Echo cache: consume-on-match and TTL expiry."""

    def setUp(self):
        self.relay = make_relay()
        self.addCleanup(self.relay.close)

    def test_remember_then_match_once(self):
        self.relay._remember(b"x")
        self.assertTrue(self.relay._is_echo(b"x"))
        self.assertFalse(self.relay._is_echo(b"x"))  # consumed

    def test_unknown_payload_is_not_echo(self):
        self.assertFalse(self.relay._is_echo(b"never-seen"))

    def test_entry_expires_after_ttl(self):
        original = main.ECHO_TTL
        main.ECHO_TTL = 0.05
        try:
            self.relay._remember(b"y")
            time.sleep(0.1)
            self.assertFalse(self.relay._is_echo(b"y"), "expired echo still matched")
        finally:
            main.ECHO_TTL = original


class ConfigValidationTest(unittest.TestCase):
    def _load(self, obj):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
        self.addCleanup(os.remove, path)
        return main.load_config(path)

    def test_valid_config_passes(self):
        cfg = self._load({"relays": [{
            "listen_port": 5000, "listen_address": "0.0.0.0",
            "destination_port": 6000, "destination_addresses": ["10.0.0.2"],
        }]})
        self.assertEqual(len(cfg), 1)

    def test_missing_relays_key_exits(self):
        with self.assertRaises(SystemExit):
            self._load({"nope": []})

    def test_relays_not_a_list_exits(self):
        with self.assertRaises(SystemExit):
            self._load({"relays": {"listen_port": 5000}})

    def test_missing_required_key_exits(self):
        with self.assertRaises(SystemExit):
            self._load({"relays": [{"listen_port": 5000}]})

    def test_destination_addresses_not_list_exits(self):
        with self.assertRaises(SystemExit):
            self._load({"relays": [{
                "listen_port": 5000, "listen_address": "0.0.0.0",
                "destination_port": 6000, "destination_addresses": "10.0.0.2",
            }]})

    def test_port_collision_exits(self):
        with self.assertRaises(SystemExit):
            self._load({"relays": [{
                "listen_port": 5000, "listen_address": "0.0.0.0",
                "destination_port": 5000, "destination_addresses": ["10.0.0.2"],
            }]})

    def test_missing_file_exits(self):
        with self.assertRaises(SystemExit):
            main.load_config("/nonexistent/path/to/config.json")


if __name__ == "__main__":
    unittest.main()
