#!/usr/bin/env python3
"""
UDP Broadcast Relay – LAN discovery over WireGuard
----------------------------------------------------
No external dependencies, works on Windows and Linux.

Usage:
  python udp_broadcast_relay.py config.json

The JSON config file must have the structure:

{
  "relays": [
    {
      "listen_port": 5000,
      "listen_address": "0.0.0.0",
      "destination_port": 6000,
      "destination_addresses": ["10.0.0.2", "10.0.0.3"]
    }
  ]
}

- listen_port       : UDP port games broadcast/listen on (local LAN side).
- listen_address    : Local IP to bind to ("0.0.0.0" for all interfaces).
- destination_port  : Dedicated relay channel between relay instances.
                      MUST differ from listen_port. Every peer must use the
                      same value so their relay sockets line up.
- destination_addresses : List of WireGuard IPs of your peers.
- broadcast_address  : (optional) Local broadcast target for re-broadcasts.
                      Defaults to "255.255.255.255". Use a subnet broadcast on
                      multi-homed hosts to pin output to the LAN interface.

How loop prevention works:
  Local game broadcasts arrive on listen_port and are forwarded (unicast) to
  each peer's destination_port. Packets from peers arrive on destination_port
  and are re-broadcast on the local LAN (listen_port). Direction is determined
  by which socket received the packet, never by inspecting the source IP, so a
  re-broadcast can never be mistaken for a fresh local broadcast and re-sent to
  peers. The one remaining echo – our own re-broadcast looping back to our own
  listen socket – is dropped via a short-lived payload-hash cache.
"""

import argparse
import json
import logging
import select
import socket
import sys
import time
from collections import defaultdict, deque
from typing import List, Dict, Any, Callable, Deque

# Seconds to suppress our own re-broadcast when it loops back to the listen
# socket. Kept short so distinct-but-identical local packets are not dropped
# for long. Tradeoff: a genuine local broadcast identical to one we relayed
# from a peer within this window is suppressed.
ECHO_TTL = 2.0

# ----------------------------------------------------------------------
class BroadcastRelay:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.listen_port = cfg["listen_port"]
        self.listen_address = cfg["listen_address"]
        self.relay_port = cfg["destination_port"]
        self.destination_addresses = cfg["destination_addresses"]
        # Where re-broadcasts are sent locally. Default is the limited broadcast
        # address; set a subnet broadcast (e.g. "192.168.1.255") on multi-homed
        # hosts to pin the re-broadcast to the LAN interface.
        self.broadcast_address = cfg.get("broadcast_address", "255.255.255.255")

        if self.relay_port == self.listen_port:
            logging.critical(
                "destination_port (%s) must differ from listen_port (%s); "
                "the relay channel needs its own port.",
                self.relay_port, self.listen_port
            )
            sys.exit(1)

        # listen_sock: receives local game broadcasts, sends re-broadcasts.
        # share=True so it can co-bind listen_port alongside the game on the
        # same host (the game owns the port; the relay must also receive there).
        self.listen_sock = self._bind(
            self.listen_address, self.listen_port, broadcast=True, share=True
        )
        # relay_sock: peer-to-peer channel. Receives from peers, sends to peers.
        # Exclusive to the relay, so no port sharing needed.
        self.relay_sock = self._bind("0.0.0.0", self.relay_port)

        # hash(payload) -> queue of expiries (monotonic). Echo-suppression
        # cache: each re-broadcast we emit is remembered so the single copy
        # that loops back to listen_sock is consumed and dropped.
        self._echo: Dict[int, Deque[float]] = defaultdict(deque)

        logging.info(
            "Relay up: local %s:%s  <->  peers %s:%s",
            self.listen_address, self.listen_port,
            self.destination_addresses, self.relay_port
        )

    def _bind(self, address: str, port: int,
              broadcast: bool = False, share: bool = False) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # SO_REUSEADDR: both OSes. On Windows it alone permits a shared bind.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # SO_REUSEPORT: Linux/BSD/macOS only (absent on Windows). Needed there
        # for two sockets to share the port and both receive broadcasts.
        if share and hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass  # kernel lacks support; SO_REUSEADDR may still suffice
        if broadcast:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind((address, port))
        except PermissionError:
            logging.critical(
                "Cannot bind to %s:%s – try running as Administrator/root.",
                address, port
            )
            sys.exit(1)
        except OSError as e:
            logging.critical("Cannot bind to %s:%s – %s", address, port, e)
            sys.exit(1)
        return sock

    def _remember(self, data: bytes) -> None:
        self._echo[hash(data)].append(time.monotonic() + ECHO_TTL)

    def _is_echo(self, data: bytes) -> bool:
        now = time.monotonic()
        # Drop empty/expired queues to bound memory (discovery traffic is low
        # volume, so an occasional full scan is cheap).
        for key in [k for k, q in self._echo.items()
                    if not q or q[-1] <= now]:
            del self._echo[key]
        q = self._echo.get(hash(data))
        if not q:
            return False
        while q and q[0] <= now:   # discard expired entries for this payload
            q.popleft()
        if q:
            q.popleft()            # consume exactly one matching echo
            return True
        return False

    def handle_listen(self) -> None:
        """Local game broadcast -> forward to peers on the relay channel."""
        data, addr = self.listen_sock.recvfrom(65535)
        if self._is_echo(data):
            logging.debug("Dropped own re-broadcast echo (len=%d)", len(data))
            return
        logging.info("Local broadcast from %s – forwarding to peers", addr[0])
        for peer in self.destination_addresses:
            self.relay_sock.sendto(data, (peer, self.relay_port))

    def handle_relay(self) -> None:
        """Packet from a peer -> re-broadcast on the local LAN."""
        data, addr = self.relay_sock.recvfrom(65535)
        logging.info("Relayed packet from peer %s – re-broadcasting locally", addr[0])
        # Mark before sending so the loop-back to our listen socket is dropped.
        self._remember(data)
        self.listen_sock.sendto(data, (self.broadcast_address, self.listen_port))

    def close(self) -> None:
        self.listen_sock.close()
        self.relay_sock.close()

# ----------------------------------------------------------------------
def load_config(path: str) -> List[Dict[str, Any]]:
    try:
        with open(path, "r") as f:
            config = json.load(f)
    except FileNotFoundError:
        logging.critical("Config file '%s' not found.", path)
        sys.exit(1)
    except json.JSONDecodeError as e:
        logging.critical("Invalid JSON in config file: %s", e)
        sys.exit(1)

    if "relays" not in config:
        logging.critical("Config must contain a 'relays' list.")
        sys.exit(1)

    relays_cfg = config["relays"]
    if not isinstance(relays_cfg, list):
        logging.critical("'relays' must be a list.")
        sys.exit(1)

    required_keys = {"listen_port", "listen_address", "destination_port", "destination_addresses"}
    for i, entry in enumerate(relays_cfg):
        missing = required_keys - entry.keys()
        if missing:
            logging.critical("Relay entry %d is missing keys: %s", i, missing)
            sys.exit(1)
        if not isinstance(entry["destination_addresses"], list):
            logging.critical("Relay entry %d: 'destination_addresses' must be a list.", i)
            sys.exit(1)
        if entry["destination_port"] == entry["listen_port"]:
            logging.critical(
                "Relay entry %d: destination_port must differ from listen_port.", i
            )
            sys.exit(1)
    return relays_cfg

# ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="UDP Broadcast Relay for LAN gaming over WireGuard"
    )
    parser.add_argument(
        "config", help="Path to JSON configuration file"
    )
    parser.add_argument(
        "--log-level", default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Set logging verbosity"
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    relays_cfg = load_config(args.config)
    relays = [BroadcastRelay(cfg) for cfg in relays_cfg]

    # Map each socket to its handler for the select loop.
    handlers: Dict[socket.socket, Callable[[], None]] = {}
    for relay in relays:
        handlers[relay.listen_sock] = relay.handle_listen
        handlers[relay.relay_sock] = relay.handle_relay

    logging.info("Relay(s) started. Press Ctrl+C to stop.")

    try:
        while True:
            readable, _, _ = select.select(list(handlers), [], [], 1.0)
            for sock in readable:
                try:
                    handlers[sock]()
                except OSError as e:
                    logging.error("Socket error: %s", e)
    except KeyboardInterrupt:
        logging.info("Shutting down.")
    finally:
        for relay in relays:
            relay.close()

if __name__ == "__main__":
    main()
