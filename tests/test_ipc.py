"""Unit tests for framed UNIX socket IPC (including payloads > 64 KB)."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from clipboard_tts.ipc import UnixSocketServer, send_socket_command


class TestIPC(unittest.TestCase):
    def test_large_payload_roundtrip_and_socket_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "daemon.sock"
            server = UnixSocketServer(sock_path, lambda msg: msg.upper())
            server.start()
            try:
                mode = stat.S_IMODE(os.stat(sock_path).st_mode)
                self.assertEqual(mode, 0o600)

                big_payload = "echo " + ("a" * 120_000)
                reply = send_socket_command(sock_path, big_payload, return_response=True)
                self.assertEqual(reply, big_payload.upper())
            finally:
                server.stop()
            self.assertFalse(sock_path.exists())


if __name__ == "__main__":
    unittest.main()
