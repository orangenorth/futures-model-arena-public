"""Run the public regression suite with loopback-only outgoing Python sockets.

This guard covers Python socket audit events, not subprocesses or native SDKs.
Tests requiring CTP provider behavior must continue to supply FakeSdk.
Intentional local test listeners can still bind a wildcard address.
"""

from ipaddress import ip_address
import socket
import sys


def _is_local_host(host):
    if host is None or host == '' or host == b'':
        # getaddrinfo(None, ...) is used to construct local bind addresses.
        return True
    if isinstance(host, bytes):
        try:
            host = host.decode('ascii')
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    if host.casefold() in ('localhost', 'localhost.'):
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or (
        address.version == 6
        and address.ipv4_mapped is not None
        and address.ipv4_mapped.is_loopback
    )


def _block_external_sockets(event, args):
    if event in ('socket.connect', 'socket.sendto'):
        connection, destination = args
        if connection.family not in (socket.AF_INET, socket.AF_INET6):
            return
        host = destination[0]
        if host in (None, '', b''):
            raise PermissionError('Offline tests cannot connect to an unspecified host')
    elif event in ('socket.getaddrinfo', 'socket.gethostbyaddr', 'socket.gethostbyname'):
        host = args[0]
    elif event == 'socket.getnameinfo':
        host = args[0][0]
    else:
        return
    if not _is_local_host(host):
        raise PermissionError(f'Offline tests cannot access non-loopback host: {host!r}')


if __name__ == '__main__':
    sys.addaudithook(_block_external_sockets)
    # Install the guard before pytest or the application is imported.
    import pytest

    raise SystemExit(pytest.main(sys.argv[1:] or ['tests/', '-q']))
