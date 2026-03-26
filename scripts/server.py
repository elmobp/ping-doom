#!/usr/bin/env python3
"""
doom-over-icmp: server
Listens for ICMP echo requests and responds with WAD chunks encoded in ping payloads.

Protocol:
  Client sends ICMP echo request with payload:
    [4 bytes magic] [4 bytes chunk_index, big-endian uint32]

  Server responds with ICMP echo reply with payload:
    [4 bytes magic] [4 bytes chunk_index] [2 bytes chunk_len] [N bytes chunk_data]

  Special chunk_index 0xFFFFFFFF = manifest request.
  Server replies with JSON manifest in payload (chunked if > MAX_PAYLOAD).

Requires root / CAP_NET_RAW.

Usage:
    sudo python3 server.py --wad DOOM1.WAD [--bind 0.0.0.0]
"""

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import zlib

try:
    import zstandard as zstd
    def compress(data): return zstd.ZstdCompressor(level=19).compress(data)
except ImportError:
    print("[warn] zstandard not found, falling back to zlib")
    def compress(data): return zlib.compress(data, level=9)

MAGIC          = b'D00M'
CHUNK_SIZE     = 1400          # bytes per chunk (fits in standard MTU with ICMP overhead)
MANIFEST_IDX   = 0xFFFFFFFF
ICMP_ECHO_REQ  = 8
ICMP_ECHO_REP  = 0
MAX_PAYLOAD    = 65507         # max UDP/ICMP payload


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b'\x00'
    s = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += (s >> 16)
    return ~s & 0xFFFF


def build_icmp_reply(identifier: int, sequence: int, payload: bytes) -> bytes:
    header = struct.pack('!BBHHH', ICMP_ECHO_REP, 0, 0, identifier, sequence)
    raw    = header + payload
    csum   = checksum(raw)
    return struct.pack('!BBHHH', ICMP_ECHO_REP, 0, csum, identifier, sequence) + payload


def parse_icmp_request(packet: bytes):
    """
    Parse an IP packet, return (icmp_type, identifier, sequence, payload) or None.
    """
    if len(packet) < 28:
        return None
    ip_header_len = (packet[0] & 0x0F) * 4
    if len(packet) < ip_header_len + 8:
        return None
    icmp = packet[ip_header_len:]
    icmp_type, _code = icmp[0], icmp[1]
    identifier, sequence = struct.unpack('!HH', icmp[4:8])
    payload = icmp[8:]
    return icmp_type, identifier, sequence, payload


def prepare_wad(wad_path: str):
    with open(wad_path, 'rb') as f:
        raw = f.read()
    compressed = compress(raw)
    chunks = [compressed[i:i+CHUNK_SIZE] for i in range(0, len(compressed), CHUNK_SIZE)]
    manifest = {
        'total_chunks': len(chunks),
        'chunk_size':   CHUNK_SIZE,
        'sha256':       sha256(raw),
        'raw_bytes':    len(raw),
        'comp_bytes':   len(compressed),
        'codec':        'zstd' if 'zstandard' in sys.modules else 'zlib',
    }
    print(f"[wad] {len(raw):,} bytes → {len(compressed):,} compressed → {len(chunks)} chunks")
    return chunks, json.dumps(manifest).encode()


def serve(wad_path: str, bind_ip: str):
    chunks, manifest_bytes = prepare_wad(wad_path)

    sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    if bind_ip != '0.0.0.0':
        sock.bind((bind_ip, 0))
    print(f"[server] listening on {bind_ip} (requires root)")
    print(f"[server] ready — {len(chunks)} chunks, manifest {len(manifest_bytes)} bytes")

    while True:
        try:
            packet, addr = sock.recvfrom(65535)
            parsed = parse_icmp_request(packet)
            if parsed is None:
                continue
            icmp_type, identifier, sequence, payload = parsed

            if icmp_type != ICMP_ECHO_REQ:
                continue
            if len(payload) < 8 or payload[:4] != MAGIC:
                continue

            chunk_idx = struct.unpack('!I', payload[4:8])[0]

            if chunk_idx == MANIFEST_IDX:
                # send manifest — may need multiple replies if large
                # for simplicity, send as single payload (manifest is small)
                reply_payload = MAGIC + struct.pack('!I', MANIFEST_IDX) + manifest_bytes
                reply = build_icmp_reply(identifier, sequence, reply_payload)
                sock.sendto(reply, addr)
                print(f"[server] {addr[0]} → manifest")

            elif chunk_idx < len(chunks):
                chunk = chunks[chunk_idx]
                reply_payload = (
                    MAGIC
                    + struct.pack('!I', chunk_idx)
                    + struct.pack('!H', len(chunk))
                    + chunk
                )
                reply = build_icmp_reply(identifier, sequence, reply_payload)
                sock.sendto(reply, addr)
                if chunk_idx % 100 == 0:
                    print(f"[server] {addr[0]} → chunk {chunk_idx}/{len(chunks)-1}")
            else:
                print(f"[server] {addr[0]} → out-of-range chunk {chunk_idx}")

        except KeyboardInterrupt:
            print("\n[server] shutting down")
            break
        except Exception as e:
            print(f"[server] error: {e}")


def main():
    parser = argparse.ArgumentParser(description='Serve Doom WAD over ICMP ping payloads')
    parser.add_argument('--wad',  required=True, help='Path to WAD file')
    parser.add_argument('--bind', default='0.0.0.0', help='Bind IP (default: all interfaces)')
    args = parser.parse_args()

    if not os.path.exists(args.wad):
        print(f"WAD not found: {args.wad}")
        sys.exit(1)

    if os.geteuid() != 0:
        print("error: raw sockets require root (sudo) or CAP_NET_RAW")
        sys.exit(1)

    serve(args.wad, args.bind)


if __name__ == '__main__':
    main()
