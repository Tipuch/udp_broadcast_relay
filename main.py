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
      "destination_port": 5000,
      "destination_addresses": ["10.0.0.2", "10.0.0.3"]
    }
  ]
}

- listen_port       : UDP port to listen for broadcasts on.
- listen_address    : Local IP to bind to ("0.0.0.0" for all interfaces).
- destination_port  : Port to send unicast packets to on remote peers.
- destination_addresses : List of WireGuard IPs of your peers.
"""

import argparse
import json
import logging
import select
import socket
import sys
from typing import List, Dict, Any

# ----------------------------------------------------------------------
class BroadcastRelay:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.listen_port = cfg["listen_port"]
        self.listen_address = cfg["listen_address"]
        self.destination_port = cfg["destination_port"]
        self.destination_addresses = cfg["destination_addresses"]
        self.sock = self._create_socket()

    def _create_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind((self.listen_address, self.listen_port))
        except PermissionError:
            logging.critical(
                "Cannot bind to %s:%s – try running as Administrator/root.",
                self.listen_address, self.listen_port
            )
            sys.exit(1)
        logging.info(
            "Listening on %s:%s for broadcasts, forwarding to %s:%s",
            self.listen_address, self.listen_port,
            self.destination_addresses, self.destination_port
        )
        return sock

    def fileno(self) -> int:
        return self.sock.fileno()

    def handle_packet(self) -> None:
        data, addr = self.sock.recvfrom(65535)
        src_ip = addr[0]
        logging.debug("Received packet from %s:%s (len=%d)", src_ip, addr[1], len(data))

        # If the packet came from a known remote peer, it is a relayed packet.
        # Re-broadcast it on the local LAN and do NOT forward again.
        if src_ip in self.destination_addresses:
            logging.info("Relayed packet from peer %s – re-broadcasting locally", src_ip)
            self.sock.sendto(data, ("255.255.255.255", self.listen_port))
        else:
            # Local broadcast – forward to all configured peers.
            logging.info("Local broadcast from %s – forwarding to peers", src_ip)
            for peer in self.destination_addresses:
                self.sock.sendto(data, (peer, self.destination_port))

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
    required_keys = {"listen_port", "listen_address", "destination_port", "destination_addresses"}
    for i, entry in enumerate(relays_cfg):
        missing = required_keys - entry.keys()
        if missing:
            logging.critical("Relay entry %d is missing keys: %s", i, missing)
            sys.exit(1)
        if not isinstance(entry["destination_addresses"], list):
            logging.critical("Relay entry %d: 'destination_addresses' must be a list.", i)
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

    logging.info("Relay(s) started. Press Ctrl+C to stop.")

    # Main event loop using select
    try:
        while True:
            readable, _, _ = select.select(relays, [], [], 1.0)
            for relay in readable:
                try:
                    relay.handle_packet()
                except OSError as e:
                    logging.error("Socket error on port %s: %s", relay.listen_port, e)
    except KeyboardInterrupt:
        logging.info("Shutting down.")
    finally:
        for relay in relays:
            relay.sock.close()

if __name__ == "__main__":
    main()
