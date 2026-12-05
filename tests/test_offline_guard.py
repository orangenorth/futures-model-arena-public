import subprocess
import sys
from pathlib import Path

from scripts.run_offline_tests import _is_local_host


def test_loopback_addresses_match_policy():
    for address in ('127.0.0.42', '::1', '::ffff:127.0.0.2', b'localhost'):
        assert _is_local_host(address)
    for address in ('0.0.0.0', '192.0.2.1', '::ffff:192.0.2.1', 'example.invalid'):
        assert not _is_local_host(address)


def test_offline_audit_hook_blocks_dns_and_tcp_udp_but_permits_local_traffic():
    root = Path(__file__).resolve().parents[1]
    code = '''
from scripts.run_offline_tests import _block_external_sockets
import socket
import sys
sys.addaudithook(_block_external_sockets)
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    with socket.create_connection(listener.getsockname(), timeout=1):
        with listener.accept()[0]:
            pass
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
    with socket.socket() as tcp:
        for attempt in (
            lambda: socket.getaddrinfo('example.invalid', 443),
            lambda: tcp.connect(('192.0.2.1', 443)),
            lambda: tcp.bind(('0.0.0.0', 0)),
            lambda: udp.sendto(b'test', ('192.0.2.1', 443)),
        ):
            try:
                attempt()
            except PermissionError as error:
                assert 'Offline tests cannot' in str(error)
            else:
                raise AssertionError('A non-loopback destination was not denied')
'''
    result = subprocess.run(
        [sys.executable, '-c', code], cwd=root, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
