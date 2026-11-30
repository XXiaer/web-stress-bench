"""WebStressBench 单元测试与本地回环集成测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from http_client import RequestResult, TargetSpec
from metrics import diagnose_limits, percentile, summarize_stage
from stress_bench import execute_benchmark


class TestMetricsAndSpec(unittest.TestCase):
    def test_target_spec_parsing(self) -> None:
        spec = TargetSpec.from_url("https://example.com:8443/v1/ping?a=1")
        self.assertEqual(spec.scheme, "https")
        self.assertEqual(spec.host, "example.com")
        self.assertEqual(spec.port, 8443)
        self.assertEqual(spec.path_and_query, "/v1/ping?a=1")
        self.assertTrue(spec.use_ssl)

    def test_percentile_calculation(self) -> None:
        vals = [10.0, 20.0, 30.0, 40.0, 50.0]
        self.assertAlmostEqual(percentile(vals, 50), 30.0)
        self.assertAlmostEqual(percentile(vals, 0), 10.0)
        self.assertAlmostEqual(percentile(vals, 100), 50.0)

    def test_summarize_and_diagnose(self) -> None:
        s1 = summarize_stage(
            1,
            10,
            2.0,
            [RequestResult(True, 200, 10.0, 128) for _ in range(100)],
        )
        s2 = summarize_stage(
            2,
            30,
            2.0,
            [RequestResult(True, 200, 20.0, 128) for _ in range(80)]
            + [RequestResult(False, 503, 50.0, 64, "HTTP_503") for _ in range(20)],
            stopped_reason="触发熔断: 错误率 20.00% > 10.00%",
        )
        diag = diagnose_limits([s1, s2], max_error_rate_pct=10.0, max_p95_ms=3000.0)
        self.assertEqual(diag.max_safe_concurrency, 10)
        self.assertEqual(diag.breaking_concurrency, 30)
        self.assertIn("5xx", diag.bottleneck_hint)


class TestLocalLoopbackBenchmark(unittest.IsolatedAsyncioTestCase):
    async def test_step_mode_with_local_mock_server(self) -> None:
        active_conns = 0

        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal active_conns
            active_conns += 1
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    # 读取剩余请求头
                    while True:
                        hdr = await reader.readline()
                        if hdr in (b"\r\n", b"\n", b""):
                            break

                    if active_conns > 12:
                        body = b'{"error":"overloaded"}'
                        resp = (
                            b"HTTP/1.1 503 Service Unavailable\r\n"
                            b"Content-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n".encode()
                            + b"Connection: keep-alive\r\n\r\n"
                            + body
                        )
                    else:
                        body = b'{"ok":true}'
                        resp = (
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n".encode()
                            + b"Connection: keep-alive\r\n\r\n"
                            + body
                        )
                    writer.write(resp)
                    await writer.drain()
            except Exception:
                pass
            finally:
                active_conns -= 1
                writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                result = await execute_benchmark(
                    {
                        "url": f"http://127.0.0.1:{port}/health",
                        "mode": "step",
                        "method": "GET",
                        "headers": {},
                        "body": "",
                        "start_concurrency": 5,
                        "step": 10,
                        "max_concurrency": 25,
                        "stage_duration": 0.4,
                        "timeout": 2.0,
                        "max_error_rate": 10.0,
                        "max_p95_ms": 3000.0,
                        "keep_alive": True,
                        "output_dir": tmpdir,
                    }
                )

                html_path = Path(result["html_report"])
                json_path = Path(result["json_report"])
                self.assertTrue(html_path.exists())
                self.assertTrue(json_path.exists())

                html_text = html_path.read_text(encoding="utf-8")
                self.assertIn("WebStressBench 极限压测报告", html_text)
                self.assertIn("<svg", html_text)

                parsed = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertEqual(parsed["diagnosis"]["max_safe_concurrency"], 5)
                self.assertEqual(parsed["diagnosis"]["breaking_concurrency"], 15)
        finally:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main(verbosity=2)
