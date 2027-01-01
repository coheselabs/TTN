"""Loopback-only networking for every process the setup harness starts.

The node agent discovers telescopes on the LAN and registers with the cloud on
its own, so an unguarded test run could reach a real mount or production.
Python puts this on every child process through PYTHONPATH.
"""
import os
import socket

if os.environ.get("TTN_HARNESS_GUARD") == "1":
    def _local(host) -> bool:
        host = str(host or "")
        return host in ("", "localhost", "::1", "0.0.0.0") or host.startswith("127.")

    def _check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _local(address[0]):
            raise OSError(f"setup harness blocks non-local traffic to {address[0]}")

    _connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
    _sendto, _getaddrinfo = socket.socket.sendto, socket.getaddrinfo

    def connect(self, address):
        _check(self, address)
        return _connect(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return _connect_ex(self, address)

    def sendto(self, data, *args):
        _check(self, args[-1])
        return _sendto(self, data, *args)

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name and not _local(name):
            raise socket.gaierror(f"setup harness blocks lookup of {name}")
        return _getaddrinfo(host, *args, **kwargs)

    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
    socket.socket.sendto, socket.getaddrinfo = sendto, getaddrinfo
