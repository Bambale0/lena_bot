"""Exercise the runner preflight without production credentials or network."""

import contextlib
import io
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import deploy_ssh_preflight


class DeploySshPreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pin = Path(temp.name) / "known_hosts"
        self.pin.write_text("test-only pin\n")

    def run_preflight(self, port=22, *, host="127.0.0.1", conflict="false", match=True):
        env = {
            "DEPLOY_HOST": host,
            "DEPLOY_PORT": str(port),
            "DEPLOY_HOST_SOURCE": "LENA_HOST",
            "DEPLOY_PORT_SOURCE": "DEPLOY_PORT",
            "DEPLOY_HOST_CONFLICT": conflict,
        }
        output = io.StringIO()
        with (
            patch.object(deploy_ssh_preflight.subprocess, "run") as keygen,
            contextlib.redirect_stdout(output),
        ):
            keygen.return_value = subprocess.CompletedProcess([], 0 if match else 1)
            result = deploy_ssh_preflight.preflight(env, self.pin)
        return result, output.getvalue(), keygen

    def test_pinned_reachable_target(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            result, output, keygen = self.run_preflight(port)
        self.assertEqual(result, 0, output)
        self.assertIn("TCP_REACHABLE", output)
        self.assertIn(f"[127.0.0.1]:{port}", keygen.call_args.args[0])
        self.assertNotIn("127.0.0.1", output)
        self.assertNotIn("test-only pin", output)

    def test_wrong_host_pin_stops_before_network(self):
        with patch.object(socket, "create_connection") as connect:
            result, output, _ = self.run_preflight(match=False)
        self.assertNotEqual(result, 0)
        self.assertIn("KNOWN_HOST_MISMATCH", output)
        connect.assert_not_called()

    def test_missing_pin_fails_closed(self):
        self.pin.unlink()
        with patch.object(socket, "create_connection") as connect:
            result, output, _ = self.run_preflight()
        self.assertNotEqual(result, 0)
        self.assertIn("KNOWN_HOSTS_MISSING", output)
        connect.assert_not_called()

    def test_invalid_port_is_not_used(self):
        result, output, keygen = self.run_preflight(65536)
        self.assertNotEqual(result, 0)
        self.assertIn("INVALID_PORT", output)
        keygen.assert_not_called()

    def test_refused_connection_is_distinct_from_pin_failure(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            result, output, _ = self.run_preflight(reserved.getsockname()[1])
        self.assertNotEqual(result, 0)
        self.assertIn("TCP_REFUSED", output)
        self.assertNotIn("127.0.0.1", output)

    def test_timeout_does_not_log_target_or_exception(self):
        with patch.object(socket, "create_connection", side_effect=TimeoutError("private target")):
            result, output, _ = self.run_preflight()
        self.assertNotEqual(result, 0)
        self.assertIn("TCP_TIMEOUT", output)
        self.assertNotIn("private target", output)

    def test_conflicting_host_secrets_fail_closed(self):
        with patch.object(socket, "create_connection") as connect:
            result, output, keygen = self.run_preflight(conflict="true")
        self.assertNotEqual(result, 0)
        self.assertIn("HOST_SECRET_CONFLICT", output)
        keygen.assert_not_called()
        connect.assert_not_called()

    def test_host_cannot_be_a_command_or_url(self):
        result, output, keygen = self.run_preflight(host="https://private.example")
        self.assertNotEqual(result, 0)
        self.assertIn("INVALID_HOST", output)
        self.assertNotIn("private.example", output)
        keygen.assert_not_called()

    def test_dns_failure_has_own_code(self):
        with patch.object(socket, "create_connection", side_effect=socket.gaierror(-2, "private host")):
            result, output, _ = self.run_preflight(host="private.example")
        self.assertNotEqual(result, 0)
        self.assertIn("DNS_FAILED", output)
        self.assertNotIn("private", output)
