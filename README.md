# UDP Broadcast Relay

Relay LAN-discovery UDP broadcasts across a WireGuard network so machines on
different physical LANs can see each other in games that use broadcast for
server discovery.

- Pure Python 3 standard library — **no dependencies**.
- Runs on **Windows and Linux** (and macOS).
- No raw sockets / no admin rights needed *if* the game allows address reuse on
  its discovery port (see [Limitations](#limitations)).

## The problem

Many LAN games find each other by sending a UDP **broadcast** (destination
`255.255.255.255:<port>`) and listening for replies on the same port. Broadcast
packets are link-local: routers do not forward them, and **WireGuard does not
carry them** either. So two players on different networks — even joined by a
WireGuard tunnel — never see each other's broadcasts.

This relay bridges that gap: it captures local broadcasts, ships them across the
tunnel as **unicast**, and re-broadcasts them on the remote LAN.

## How it works

To a game, "finding a LAN server" just means *a broadcast arrives on its
discovery port from a local interface* — it can't tell native from relayed.
The relay manufactures exactly that on each LAN, in three transforms:

1. **Broadcast → unicast** — local relay rewrites `255.255.255.255:5000` as
   unicast to the peer's WireGuard IP (`10.0.0.2:6000`), which WG *will* route.
2. **Tunnel hop** — WireGuard carries it as ordinary encrypted unicast.
3. **Unicast → broadcast** — remote relay re-emits a real local broadcast on the
   peer's LAN; its game registers a "LAN" server.

WireGuard supplies the routable overlay (`10.0.0.0/24`, via `AllowedIPs`); the
relay does the broadcast↔unicast translation. Neither alone suffices.

**After discovery** the game switches to direct traffic — whether that works:

| Game's follow-up uses…                     | Works? |
|--------------------------------------------|:------:|
| Broadcast (relayed both ways)              | ✅ |
| Address in payload = the WireGuard IP      | ✅ |
| UDP source address of the probe            | ⚠️ source is the local relay, not the original game |
| Private LAN IP (`192.168.x.x`) in payload  | ❌ not routable across the tunnel |

## Scenario: one Linux player, one Windows player

Two friends, each on their own home network, joined by WireGuard.

```
              WireGuard tunnel (encrypted unicast over the Internet)
   ┌───────────────────────────── 10.0.0.0/24 ─────────────────────────────┐
   │                                                                        │
┌──┴───────────────────────────┐                      ┌────────────────────┴──┐
│  PLAYER 1  (Linux)            │                      │  PLAYER 2  (Windows)   │
│  WG ip: 10.0.0.1   (wg0)      │                      │  WG ip: 10.0.0.2  (wg) │
│                               │                      │                        │
│  ┌─────────┐   ┌──────────┐   │                      │  ┌──────────┐  ┌──────┐│
│  │  GAME   │   │  RELAY   │   │                      │  │  RELAY   │  │ GAME ││
│  │ :5000   │   │ listen   │   │                      │  │ listen   │  │:5000 ││
│  │ bcast & │   │  :5000   │   │                      │  │  :5000   │  │bcast ││
│  │ listen  │   │ relay ch │   │                      │  │ relay ch │  │ &    ││
│  └────┬────┘   │  :6000   │   │                      │  │  :6000   │  │listen││
│       │        └────┬─────┘   │                      │  └────┬─────┘  └──┬───┘│
│       │             │         │                      │       │           │   │
│  (1) game broadcasts│         │                      │       │           │   │
│  255.255.255.255:5000         │                      │       │           │   │
│       └────────────►│ (2) relay's listen :5000 socket│       │           │   │
│                     │     receives it                │       │           │   │
│                     │ (3) forward as UNICAST to peer │       │           │   │
│                     │     10.0.0.2:6000  ────────────┼──────►│ (4) relay's    │
│                     │     (across WireGuard)         │       │   relay :6000  │
│                     │                                │       │   socket recvs │
│                     │                                │ (5) re-broadcast on    │
│                     │                                │   255.255.255.255:5000 │
│                     │                                │       └──────────►│ (6)│
│                     │                                │                game sees│
│                     │                                │                a "LAN"  │
│                     │                                │                server   │
└───────────────────────────────┘                      └───────────────────────┘
```

The reverse direction (Player 2 → Player 1) is symmetric.

### Why two ports (`listen` 5000 vs `relay channel` 6000)?

The game owns `:5000` on **every** interface (it binds `0.0.0.0:5000`). If the
relay also moved inter-peer traffic over `:5000`, a unicast arriving from a peer
could be grabbed by the game socket instead of the relay, and a re-broadcast
could be mistaken for a fresh local broadcast and sent back across the tunnel —
a packet storm.

So the relay keeps a **separate channel** (`destination_port`, e.g. `6000`) for
peer-to-peer traffic:

- **listen port (5000)** — the game's port. Local broadcasts in, re-broadcasts out.
- **relay channel (6000)** — only relays talk here. Every peer must use the same value.

Direction is decided by **which socket received the packet**, never by guessing
the source IP. The only echo that remains — our own re-broadcast looping back to
our own `:5000` socket — is dropped by a short-lived payload cache, so it is
never re-sent across the tunnel.

## Configuration

Each machine runs the relay with its **own** config: list every *other* peer's
WireGuard IP in `destination_addresses`.

**Player 1 — Linux** (`config.json`):

```json
{
  "relays": [
    {
      "listen_port": 5000,
      "listen_address": "0.0.0.0",
      "destination_port": 6000,
      "destination_addresses": ["10.0.0.2"]
    }
  ]
}
```

**Player 2 — Windows** (`config.json`):

```json
{
  "relays": [
    {
      "listen_port": 5000,
      "listen_address": "0.0.0.0",
      "destination_port": 6000,
      "destination_addresses": ["10.0.0.1"]
    }
  ]
}
```

| Field | Meaning |
|-------|---------|
| `listen_port` | UDP port the game broadcasts/listens on. |
| `listen_address` | Local bind address; `0.0.0.0` = all interfaces. |
| `destination_port` | Relay-to-relay channel. **Must differ from `listen_port`** and match across peers. |
| `destination_addresses` | WireGuard IPs of the *other* peers. |
| `broadcast_address` | *(optional)* Local re-broadcast target. Default `255.255.255.255`; set a subnet broadcast (e.g. `192.168.1.255`) on multi-homed hosts. |

Multiple games at once: add more entries to `relays` (each with its own port pair).

## Running

Both OSes:

```sh
python main.py config.json
# verbose:
python main.py config.json --log-level DEBUG
```

Leave it running while you play. `Ctrl+C` to stop.

- **Linux**: may need `sudo` only if `listen_port` < 1024.
- **Windows**: allow `python.exe` through Windows Defender Firewall (private network) the first time.

## How it handles loops

1. **Direction by socket, not by IP** — a packet on the relay channel is always
   "from a peer"; a packet on the listen port is always "local". No fragile
   source-IP matching.
2. **Echo suppression** — before re-broadcasting a peer's packet, the relay
   records its payload hash. The copy that loops back to its own listen socket
   matches and is dropped (consumed once, so a later *genuine* identical local
   broadcast still goes through).

## Limitations

- **Same-host port sharing.** When the relay runs on the *same* machine as the
  game, both must bind `:5000`. The relay sets `SO_REUSEADDR` (and `SO_REUSEPORT`
  where available — Linux/BSD/macOS, not Windows). This works only if the game's
  discovery socket *also* permits address reuse (most do). If a game grabs the
  port exclusively, run the relay on a **separate box/router** on each LAN, or
  use a raw-socket relay (e.g. `udp-broadcast-relay-redux`).
- **Broadcast only.** Multicast-based discovery (e.g. SSDP/mDNS games) is not
  handled.
- **Trusted peers.** Whatever a peer sends is re-broadcast on your LAN. Only
  list peers you trust; WireGuard already authenticates the tunnel.
- **Echo window.** A genuine local broadcast byte-identical to one relayed from
  a peer within `ECHO_TTL` (2 s) may be suppressed. Harmless for periodic
  discovery beacons.

## Tests

Real UDP sockets on loopback, no mocks:

```sh
python -m unittest test_relay -v
```
