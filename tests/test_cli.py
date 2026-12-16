import unittest

from lan_speed_tester.cli import build_parser


class CLITests(unittest.TestCase):
    def test_server_defaults(self):
        args = build_parser().parse_args(["server"])
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 8765)
        self.assertEqual(args.max_clients, 16)
        self.assertEqual(args.max_transfer_seconds, 120.0)
        self.assertEqual(args.max_transfer_bytes, 8 * 1024 * 1024 * 1024)
        self.assertIsNone(args.tls_certfile)
        self.assertIsNone(args.tls_keyfile)
        self.assertFalse(args.require_auth)
        self.assertFalse(args.disable_udp)

    def test_test_defaults(self):
        args = build_parser().parse_args(["test", "192.168.1.10"])
        self.assertEqual(args.host, "192.168.1.10")
        self.assertEqual(args.port, 8765)
        self.assertEqual(args.duration, 10.0)
        self.assertFalse(args.json)

    def test_ping_defaults(self):
        args = build_parser().parse_args(["ping", "192.168.1.10"])
        self.assertEqual(args.count, 10)
        self.assertEqual(args.interval, 1.0)
        self.assertEqual(args.port, 8765)

    def test_udp_test_defaults(self):
        args = build_parser().parse_args(["udp-test", "192.168.1.10"])
        self.assertEqual(args.probes, 100)
        self.assertEqual(args.interval, 0.02)
        self.assertEqual(args.timeout, 1.0)
        self.assertEqual(args.port, 8765)

    def test_benchmark_profile_defaults(self):
        args = build_parser().parse_args(["benchmark", "192.168.1.10"])
        self.assertEqual(args.profile, "normal")
        self.assertIsNone(args.streams)
        self.assertIsNone(args.repeat)
        self.assertIsNone(args.duration)
        self.assertIsNone(args.chunk_size)
        self.assertFalse(args.json)

    def test_benchmark_overrides(self):
        args = build_parser().parse_args([
            "benchmark",
            "192.168.1.10",
            "--profile",
            "intensive",
            "--streams",
            "6",
            "--repeat",
            "2",
            "--duration",
            "1.5",
        ])
        self.assertEqual(args.profile, "intensive")
        self.assertEqual(args.streams, 6)
        self.assertEqual(args.repeat, 2)
        self.assertEqual(args.duration, 1.5)

    def test_tcp_security_options(self):
        args = build_parser().parse_args([
            "test", "192.168.1.10",
            "--tls", "--tls-ca-file", "lan-ca.pem",
            "--tls-server-name", "lan-server",
            "--auth",
        ])
        self.assertTrue(args.tls)
        self.assertEqual(args.tls_ca_file, "lan-ca.pem")
        self.assertEqual(args.tls_server_name, "lan-server")
        self.assertTrue(args.auth)

    def test_server_tls_and_auth_options(self):
        args = build_parser().parse_args([
            "server",
            "--tls-certfile", "server-cert.pem",
            "--tls-keyfile", "server-key.pem",
            "--require-auth",
            "--disable-udp",
        ])
        self.assertEqual(args.tls_certfile, "server-cert.pem")
        self.assertEqual(args.tls_keyfile, "server-key.pem")
        self.assertTrue(args.require_auth)
        self.assertTrue(args.disable_udp)


if __name__ == "__main__":
    unittest.main()
