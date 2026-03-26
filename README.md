# doom-over-icmp

Play Doom by fetching the WAD file entirely over ICMP ping payloads.

No HTTP. No TCP. No UDP. Just ping.

```
$ sudo ./doom.sh serve DOOM1.WAD
[wad] 4,196,020 bytes → 2,101,334 compressed → 1,501 chunks
[server] listening on 0.0.0.0 (requires root)
[server] ready — 1,501 chunks, manifest 187 bytes
[server] 203.0.113.42 → manifest
[server] 203.0.113.42 → chunk 0/1500
[server] 203.0.113.42 → chunk 100/1500
...
```

```
$ sudo ./doom.sh play 203.0.113.1
[client] fetching manifest...
[client] server reports 1,501 chunks, 4,196,020 bytes WAD, codec=zstd
[client] 1501/1501 chunks (100%)
[client] reassembling...
[client] OK — sha256:7d4f2a1b
[launch] crispy-doom -iwad /tmp/doom-over-icmp-xxxx/doom.wad
```

---

## How it works

ICMP echo request ("ping") packets contain an arbitrary data payload. Nothing in the ICMP spec says what goes there — `ping` usually puts timestamps or padding. We put Doom.

### Protocol

```
Client → Server  (ICMP echo request):
  [4 bytes]  magic: "D00M"
  [4 bytes]  chunk index (uint32 big-endian)
             0xFFFFFFFF = manifest request

Server → Client  (ICMP echo reply):
  [4 bytes]  magic: "D00M"
  [4 bytes]  chunk index (echoed)
  [2 bytes]  chunk length (uint16)       ← omitted for manifest
  [N bytes]  chunk data
```

### Flow

1. **Server** loads `DOOM1.WAD`, compresses with zstd (level 19), splits into 1,400-byte chunks, holds them in memory.
2. **Client** opens a raw ICMP socket, sends a manifest request ping, learns the total chunk count.
3. **Client** spawns N worker threads (default 8), each sending chunk-request pings in parallel and collecting replies via a shared receive loop.
4. Once all chunks are received, the client concatenates, decompresses, verifies sha256, writes to a temp file, launches the Doom engine, then deletes the file.

The WAD never lives on the client's disk longer than the game session. During transfer it exists only as ICMP payloads in flight.

### Why 1,400 bytes per chunk?

Standard Ethernet MTU is 1,500 bytes. IP header is 20 bytes, ICMP header is 8 bytes. That leaves 1,472 bytes of payload. We use 1,400 to leave headroom for our own header and avoid fragmentation on networks with slightly smaller MTUs.

### Why raw sockets?

The OS ICMP stack handles `ping` at a level that doesn't expose payload bytes to userspace. To stuff arbitrary data into ping payloads and read them back, both sides need `SOCK_RAW` — which requires root or `CAP_NET_RAW`.

---

## Quick start

### Prerequisites

```bash
pip install zstandard   # on both server and client

# A Doom engine on the CLIENT machine:
brew install crispy-doom          # macOS
sudo apt install crispy-doom      # Ubuntu/Debian
# Windows: https://github.com/fabiangreffrath/crispy-doom/releases
```

You need a WAD file on the **server** only. `DOOM1.WAD` (shareware, free):
- https://distro.ibiblio.org/slitaz/sources/packages/d/doom1.wad

### Server (the machine with the WAD)

```bash
sudo ./doom.sh serve DOOM1.WAD

# bind to a specific interface
sudo ./doom.sh serve DOOM1.WAD --bind 10.0.0.1
```

### Client (the machine that wants to play)

```bash
sudo ./doom.sh play 203.0.113.1

# more workers = faster transfer (default: 8)
sudo ./doom.sh play 203.0.113.1 --workers 16

# keep the WAD after the game exits
sudo ./doom.sh play 203.0.113.1 --keep-wad ./doom.wad

# pass args to the engine
sudo ./doom.sh play 203.0.113.1 --doom-args "-warp 1 1 -skill 4"

# use a specific engine
sudo ./doom.sh play 203.0.113.1 --engine gzdoom
```

### Direct Python

```bash
# server
sudo python3 scripts/server.py --wad DOOM1.WAD

# client
sudo python3 scripts/client.py --server 203.0.113.1 --workers 16
```

---

## Transfer speed

On a LAN (gigabit), 8 parallel workers fetch ~1,500 chunks in a few seconds.
On the internet, latency dominates — expect 1–3 minutes depending on RTT and packet loss.

Each chunk is one round-trip. With 1,500 chunks and 8 workers:
- 10ms RTT → ~19 seconds
- 50ms RTT → ~94 seconds
- 100ms RTT → ~188 seconds

Increase `--workers` to trade parallelism for throughput. The server handles concurrent requests from multiple sequence numbers.

**Packet loss** is handled by per-chunk retry (up to 5 attempts with backoff). If your network drops >20% of pings you're going to have a bad time.

---

## Firewall considerations

Many networks and firewalls block or rate-limit ICMP. This project will not work if:
- The server's firewall drops inbound ICMP echo requests
- The client's firewall drops inbound ICMP echo replies
- A middlebox strips ICMP payloads above a certain size (some corporate firewalls do this)
- The ISP rate-limits ICMP (common on cloud providers — see below)

### Cloud providers

| Provider | ICMP status |
|---|---|
| AWS EC2 | ICMP allowed by default in security groups if you open it. Payload size sometimes limited. |
| GCP Compute | ICMP allowed but payload may be rate-limited. Works on same-VPC. |
| Hetzner | Works fine. |
| Home server / VPS | Usually fine. |
| Corporate network | Almost certainly blocked. Use a VPN. |

### Quick firewall check

```bash
# On server, verify large pings reach it:
ping -c 3 -s 1400 <server-ip>

# If you see "Frag needed" or timeouts: your path doesn't support 1,400-byte payloads.
# Lower CHUNK_SIZE in server.py to 500 and retry.
```

---

## Cursed properties

**The network path IS the delivery mechanism**

Every router between client and server sees ICMP traffic with large, suspiciously structured payloads. To any network monitoring tool it looks like someone is running an extremely aggressive ping flood. This is technically accurate.

**`tcpdump` shows you Doom downloading itself**

```bash
sudo tcpdump -i eth0 icmp and greater 200
```

You will see thousands of ping replies, all roughly the same size, arriving in bursts. If you `tcpdump -X` and squint, you can see base85 character runs in the payload bytes.

**`ping` becomes your progress bar**

```bash
# In another terminal while transfer is running:
sudo tcpdump -i eth0 -q icmp | grep -c "reply"
```

**Packet loss means corrupted Doom**

If a chunk fails all 5 retries, the client exits. If somehow a corrupt chunk slips through (shouldn't happen — we check length), you get a corrupted WAD. The engine will either crash or load a broken level. The game becomes a reflection of your network quality.

**It works over the internet**

Nothing in the protocol requires LAN. If both ends have public IPs and ICMP isn't blocked, this works over any distance. Someone in Jakarta can fetch a WAD from a server in Frankfurt entirely via ping. Latency will make it slow. It will still work.

**You can serve multiple clients simultaneously**

The server is stateless — it just answers chunk requests. Ten clients can fetch the WAD at the same time, each getting their own stream of ICMP replies. The server doesn't know or care.

---

## File layout

```
doom-over-icmp/
├── README.md
├── doom.sh              # convenience wrapper (requires sudo)
└── scripts/
    ├── server.py        # serve WAD chunks in ICMP echo replies
    └── client.py        # fetch chunks via pings, reconstruct, launch
```

---

## Why not just use HTTP?

Because HTTP is designed for this. Where's the fun in that.

---

## See also

- [doom-over-dns](https://github.com/resumex/doom-over-dns) — the original cursed Doom transport
- [doom-over-git](../doom-over-git/) — WAD stored in git commit messages

---

## License

MIT. DOOM1.WAD is id Software shareware — free to distribute, not to sell.
Pinging a server 1,500 times in rapid succession without permission may violate terms of service or acceptable use policies. Point this at your own server.
