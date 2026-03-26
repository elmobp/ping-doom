#!/usr/bin/env python3
"""
doom-over-icmp: client
Fetches a Doom WAD by sending ICMP echo requests and reading the payloads
of the echo replies. Reconstructs the WAD in memory, writes to a temp file,
launches Doom, then deletes the file.

Requires root / CAP_NET_RAW (raw socket for ICMP).

Usage:
    sudo python3 client.py --server 1.2.3.4 [--engine crispy-doom] [--workers 8]
"""

import argparse
import base64
import hashlib
import json
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

try:
    import zstandard as zstd
    def decompress(data, max_size=128*1024*1024):
        return zstd.ZstdDecompressor().decompress(data, max_output_size=max_size)
    CODEC = 'zstd'
except ImportError:
    import zlib
    def decompress(data, max_size=None):
        return zlib.decompress(data)
    CODEC = 'zlib'

MAGIC          = b'D00M'
MANIFEST_IDX   = 0xFFFFFFFF
ICMP_ECHO_REQ  = 8
ICMP_ECHO_REP  = 0
TIMEOUT        = 3.0           # seconds per chunk before retry
MAX_RETRIES    = 5
DEFAULT_WORKERS = 8            # parallel ping streams

KNOWN_ENGINES = [
    'crispy-doom', 'chocolate-doom', 'prboom-plus', 'prboom',
    'gzdoom', 'zdoom', 'doom',
]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b'\x00'
    s = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += (s >> 16)
    return ~s & 0xFFFF


def build_icmp_request(identifier: int, sequence: int, payload: bytes) -> bytes:
    header = struct.pack('!BBHHH', ICMP_ECHO_REQ, 0, 0, identifier, sequence)
    raw    = header + payload
    csum   = checksum(raw)
    return struct.pack('!BBHHH', ICMP_ECHO_REQ, 0, csum, identifier, sequence) + payload


class IcmpTransport:
    """Thread-safe raw ICMP socket wrapper."""

    def __init__(self, server_ip: str):
        self.server_ip  = server_ip
        self.sock       = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        self.sock.settimeout(TIMEOUT)
        self._lock      = threading.Lock()
        self._pending: dict[int, queue.Queue] = {}   # sequence → response queue
        self._ident     = os.getpid() & 0xFFFF
        self._seq       = 0
        self._listener  = threading.Thread(target=self._recv_loop, daemon=True)
        self._listener.start()

    def _next_seq(self) -> int:
        with self._lock:
            self._seq = (self._seq + 1) & 0xFFFF
            return self._seq

    def _recv_loop(self):
        while True:
            try:
                packet, addr = self.sock.recvfrom(65535)
                if addr[0] != self.server_ip:
                    continue
                ip_header_len = (packet[0] & 0x0F) * 4
                icmp = packet[ip_header_len:]
                if len(icmp) < 8:
                    continue
                icmp_type = icmp[0]
                if icmp_type != ICMP_ECHO_REP:
                    continue
                identifier, sequence = struct.unpack('!HH', icmp[4:8])
                if identifier != self._ident:
                    continue
                payload = icmp[8:]
                with self._lock:
                    q = self._pending.get(sequence)
                if q:
                    q.put(payload)
            except socket.timeout:
                continue
            except Exception:
                continue

    def request(self, chunk_idx: int) -> bytes | None:
        seq = self._next_seq()
        payload = MAGIC + struct.pack('!I', chunk_idx)
        packet  = build_icmp_request(self._ident, seq, payload)

        q: queue.Queue = queue.Queue()
        with self._lock:
            self._pending[seq] = q

        try:
            self.sock.sendto(packet, (self.server_ip, 0))
            response = q.get(timeout=TIMEOUT)
            return response
        except queue.Empty:
            return None
        finally:
            with self._lock:
                self._pending.pop(seq, None)


def fetch_manifest(transport: IcmpTransport) -> dict:
    print("[client] fetching manifest...")
    for attempt in range(MAX_RETRIES):
        response = transport.request(MANIFEST_IDX)
        if response and response[:4] == MAGIC:
            idx = struct.unpack('!I', response[4:8])[0]
            if idx == MANIFEST_IDX:
                manifest_bytes = response[8:]
                return json.loads(manifest_bytes.decode())
        print(f"[client] manifest attempt {attempt+1}/{MAX_RETRIES} failed, retrying...")
        time.sleep(0.5)
    print("[client] failed to fetch manifest after retries")
    sys.exit(1)


def fetch_chunk(transport: IcmpTransport, chunk_idx: int) -> bytes:
    for attempt in range(MAX_RETRIES):
        response = transport.request(chunk_idx)
        if response and response[:4] == MAGIC:
            idx = struct.unpack('!I', response[4:8])[0]
            if idx == chunk_idx and len(response) >= 10:
                chunk_len = struct.unpack('!H', response[8:10])[0]
                chunk     = response[10:10+chunk_len]
                if len(chunk) == chunk_len:
                    return chunk
        time.sleep(0.1 * (attempt + 1))
    raise RuntimeError(f"chunk {chunk_idx} failed after {MAX_RETRIES} attempts")


def fetch_all_chunks(transport: IcmpTransport, total: int, workers: int) -> list[bytes | None]:
    chunks: list[bytes | None] = [None] * total
    work_q: queue.Queue = queue.Queue()
    failed: list[int] = []
    lock = threading.Lock()

    for i in range(total):
        work_q.put(i)

    done_count = [0]

    def worker():
        while True:
            try:
                idx = work_q.get_nowait()
            except queue.Empty:
                return
            try:
                chunk = fetch_chunk(transport, idx)
                chunks[idx] = chunk
                with lock:
                    done_count[0] += 1
                    if done_count[0] % 100 == 0 or done_count[0] == total:
                        pct = done_count[0] / total * 100
                        print(f"\r[client] {done_count[0]}/{total} chunks ({pct:.0f}%)", end='', flush=True)
            except RuntimeError as e:
                with lock:
                    failed.append(idx)
                    print(f"\n[client] {e}")
            finally:
                work_q.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    print()  # newline after progress

    if failed:
        print(f"[client] {len(failed)} chunks failed: {failed[:10]}")
        sys.exit(1)

    return chunks


def find_engine(preferred: str | None) -> str:
    candidates = ([preferred] if preferred else []) + KNOWN_ENGINES
    for name in candidates:
        path = shutil.which(name)
        if path:
            return path
    print("No Doom engine found on PATH.")
    print(f"Install one of: {', '.join(KNOWN_ENGINES)}")
    print("  macOS:  brew install crispy-doom")
    print("  Ubuntu: sudo apt install crispy-doom")
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description='Fetch Doom WAD via ICMP ping and launch')
    parser.add_argument('--server',    required=True, help='IP of the doom-over-icmp server')
    parser.add_argument('--engine',    default=None,  help='Doom engine binary (default: auto-detect)')
    parser.add_argument('--workers',   type=int, default=DEFAULT_WORKERS, help='Parallel ICMP streams')
    parser.add_argument('--keep-wad',  default=None,  help='Save extracted WAD to this path')
    parser.add_argument('--doom-args', default='',    help='Extra args for the engine')
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("error: raw sockets require root (sudo) or CAP_NET_RAW")
        sys.exit(1)

    transport = IcmpTransport(args.server)
    manifest  = fetch_manifest(transport)

    print(f"[client] server reports {manifest['total_chunks']} chunks, "
          f"{manifest['raw_bytes']:,} bytes WAD, codec={manifest['codec']}")

    if manifest['codec'] == 'zstd' and CODEC != 'zstd':
        print("[client] server used zstd but zstandard not installed: pip install zstandard")
        sys.exit(1)

    chunks = fetch_all_chunks(transport, manifest['total_chunks'], args.workers)

    print("[client] reassembling...")
    compressed = b''.join(chunks)
    raw        = decompress(compressed)

    actual_sha = sha256(raw)
    if actual_sha != manifest['sha256']:
        print(f"[client] CHECKSUM MISMATCH — expected {manifest['sha256']}, got {actual_sha}")
        sys.exit(1)
    print(f"[client] OK — sha256:{actual_sha}")

    tmpdir = tempfile.mkdtemp(prefix='doom-over-icmp-')
    try:
        wad_path = args.keep_wad or os.path.join(tmpdir, 'doom.wad')
        with open(wad_path, 'wb') as f:
            f.write(raw)
        print(f"[wad] written to {wad_path}")

        engine = find_engine(args.engine)
        cmd    = [engine, '-iwad', wad_path]
        if args.doom_args:
            cmd += args.doom_args.split()

        print(f"[launch] {' '.join(cmd)}\n")
        subprocess.run(cmd)

    finally:
        if not args.keep_wad:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == '__main__':
    main()
