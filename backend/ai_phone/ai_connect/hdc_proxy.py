"""Identify local AI Phone HDC listeners without sending bytes to HDC."""
from __future__ import annotations

import asyncio
import errno
import re
import secrets
import socket
import time
from collections.abc import Iterable


_LOOPBACK = "127.0.0.1"
_LOCAL_TARGET = re.compile(r"127\.0\.0\.1:([1-9][0-9]{0,4})")
_QUERY = b"ai-phone-hdc-proxy/v1?"
_REPLY = b"ai-phone-hdc-proxy/v1!"
_NONCE_BYTES = 16
_PROBE_TIMEOUT = 0.15
_ADDRESS_IN_USE = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)}


class _Marker(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if (len(data) == len(_QUERY) + _NONCE_BYTES and data.startswith(_QUERY)
                and not self.transport.is_closing()):
            self.transport.sendto(_REPLY + data[len(_QUERY):], addr)


async def listen_hdc_proxy(bridge):
    """Bind an identity responder on the same loopback port using UDP."""
    loop = asyncio.get_running_loop()
    for _ in range(8):
        server = await asyncio.start_server(bridge, _LOOPBACK, 0)
        try:
            marker, _ = await loop.create_datagram_endpoint(_Marker, local_addr=server.sockets[0].getsockname())
        except BaseException as exc:
            server.close()
            await server.wait_closed()
            if isinstance(exc, OSError) and exc.errno in _ADDRESS_IN_USE:
                continue  # TCP picked an ephemeral port that was already in use for UDP.
            raise
        return server, marker
    raise OSError(errno.EADDRINUSE, "Could not allocate a local HDC proxy port")


def forwarded_hdc_targets(serials: Iterable[str]) -> set[str]:
    """Return only targets that answer a fresh, port-specific loopback probe."""
    targets = {}
    for serial in serials:
        match = _LOCAL_TARGET.fullmatch(serial)
        if match is not None and (port := int(match[1])) <= 65535:
            targets[port] = serial
    if not targets:
        return set()

    nonce = secrets.token_bytes(_NONCE_BYTES)
    forwarded = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((_LOOPBACK, 0))
            probe.setblocking(False)
            pending = set()
            for port in targets:
                try:
                    probe.sendto(_QUERY + nonce, (_LOOPBACK, port))
                    pending.add(port)
                except OSError:
                    continue
            deadline = time.monotonic() + _PROBE_TIMEOUT
            while pending and (remaining := deadline - time.monotonic()) > 0:
                probe.settimeout(remaining)
                try:
                    reply, (host, port) = probe.recvfrom(65536)
                except (ConnectionRefusedError, ConnectionResetError):
                    continue  # A plain TCP target need not have a UDP listener.
                if host == _LOOPBACK and port in pending and reply == _REPLY + nonce:
                    forwarded.add(targets[port])
                    pending.remove(port)
    except OSError:
        pass  # Timeouts and probe errors provide no evidence that a target is a proxy.
    return forwarded
