"""轻量级异步 HTTP/1.1 客户端（支持 Keep-Alive 连接复用与精确耗时统计）。"""

from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse


@dataclass(slots=True)
class RequestResult:
    """单次请求执行结果。"""

    ok: bool
    status_code: int
    latency_ms: float
    bytes_received: int
    error_type: str = ""


@dataclass(slots=True)
class TargetSpec:
    """解析后的目标请求规格。"""

    scheme: str
    host: str
    port: int
    path_and_query: str
    method: str
    headers: Dict[str, str]
    body: bytes
    use_ssl: bool

    @classmethod
    def from_url(
        cls,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        body: bytes = b"",
    ) -> "TargetSpec":
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"不支持的协议: {parsed.scheme!r}，仅支持 http/https")
        if not parsed.hostname:
            raise ValueError(f"无效的 URL: {url!r}")

        use_ssl = parsed.scheme == "https"
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        merged_headers: Dict[str, str] = {
            "Host": parsed.netloc,
            "User-Agent": "WebStressBench/1.0",
            "Accept": "*/*",
        }
        if headers:
            merged_headers.update(headers)

        return cls(
            scheme=parsed.scheme,
            host=parsed.hostname,
            port=port,
            path_and_query=path,
            method=method.upper(),
            headers=merged_headers,
            body=body,
            use_ssl=use_ssl,
        )


def build_raw_request(spec: TargetSpec, keep_alive: bool) -> bytes:
    """构造 HTTP/1.1 原始请求字节流。"""
    headers = dict(spec.headers)
    headers["Connection"] = "keep-alive" if keep_alive else "close"
    if spec.body:
        headers.setdefault("Content-Length", str(len(spec.body)))

    lines = [f"{spec.method} {spec.path_and_query} HTTP/1.1"]
    for k, v in headers.items():
        lines.append(f"{k}: {v}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return head + spec.body if spec.body else head


class AsyncHttpConnection:
    """单个异步 TCP/TLS HTTP/1.1 连接，支持复用。"""

    def __init__(
        self,
        spec: TargetSpec,
        timeout: float,
        keep_alive: bool = True,
        verify_ssl: bool = False,
    ) -> None:
        self.spec = spec
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self._raw_req = build_raw_request(spec, keep_alive)
        self._ssl_ctx: Optional[ssl.SSLContext] = None
        if spec.use_ssl:
            ctx = ssl.create_default_context()
            if not verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx

    async def _ensure_connected(self) -> None:
        if self.writer is not None and not self.writer.is_closing():
            return
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(
                self.spec.host,
                self.spec.port,
                ssl=self._ssl_ctx,
            ),
            timeout=self.timeout,
        )

    async def close(self) -> None:
        if self.writer is not None:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass
            finally:
                self.reader = None
                self.writer = None

    async def _read_headers(self) -> Tuple[int, Dict[str, str], int]:
        assert self.reader is not None
        status_line = await asyncio.wait_for(self.reader.readline(), timeout=self.timeout)
        if not status_line:
            raise ConnectionResetError("服务端关闭了连接")

        parts = status_line.decode("latin-1", errors="replace").strip().split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise ValueError(f"非法响应状态行: {status_line!r}")
        status_code = int(parts[1])
        total_bytes = len(status_line)

        resp_headers: Dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(self.reader.readline(), timeout=self.timeout)
            total_bytes += len(line)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("latin-1", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()

        return status_code, resp_headers, total_bytes

    async def _read_body(self, status_code: int, resp_headers: Dict[str, str]) -> Tuple[int, bool]:
        """读取响应体，返回 (读取字节数, 连接是否可继续复用)。"""
        assert self.reader is not None
        if self.spec.method == "HEAD" or status_code in (204, 304) or (100 <= status_code < 200):
            return 0, resp_headers.get("connection", "").lower() != "close"

        transfer_encoding = resp_headers.get("transfer-encoding", "").lower()
        if "chunked" in transfer_encoding:
            total = 0
            while True:
                size_line = await asyncio.wait_for(self.reader.readline(), timeout=self.timeout)
                total += len(size_line)
                size_str = size_line.split(b";", 1)[0].strip()
                if not size_str:
                    raise ConnectionResetError("chunked 编码提前结束")
                chunk_size = int(size_str, 16)
                if chunk_size == 0:
                    while True:
                        trailer = await asyncio.wait_for(self.reader.readline(), timeout=self.timeout)
                        total += len(trailer)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                data = await asyncio.wait_for(self.reader.readexactly(chunk_size + 2), timeout=self.timeout)
                total += len(data)
            can_reuse = resp_headers.get("connection", "").lower() != "close"
            return total, can_reuse

        if "content-length" in resp_headers:
            length = int(resp_headers["content-length"])
            if length > 0:
                data = await asyncio.wait_for(self.reader.readexactly(length), timeout=self.timeout)
                read_len = len(data)
            else:
                read_len = 0
            can_reuse = resp_headers.get("connection", "").lower() != "close"
            return read_len, can_reuse

        # 无 Content-Length 且非 chunked：读取直到服务端关闭连接
        rest = await asyncio.wait_for(self.reader.read(), timeout=self.timeout)
        return len(rest), False

    async def send_once(self) -> RequestResult:
        start = time.perf_counter()
        try:
            await self._ensure_connected()
            assert self.writer is not None
            self.writer.write(self._raw_req)
            await asyncio.wait_for(self.writer.drain(), timeout=self.timeout)

            status_code, resp_headers, head_bytes = await self._read_headers()
            body_bytes, server_keep_alive = await self._read_body(status_code, resp_headers)
            latency_ms = (time.perf_counter() - start) * 1000.0

            if not self.keep_alive or not server_keep_alive:
                await self.close()

            ok = 200 <= status_code < 400
            error_type = "" if ok else f"HTTP_{status_code}"
            return RequestResult(
                ok=ok,
                status_code=status_code,
                latency_ms=latency_ms,
                bytes_received=head_bytes + body_bytes,
                error_type=error_type,
            )
        except asyncio.TimeoutError:
            await self.close()
            return RequestResult(
                ok=False,
                status_code=0,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                bytes_received=0,
                error_type="TimeoutError",
            )
        except ConnectionRefusedError:
            await self.close()
            return RequestResult(
                ok=False,
                status_code=0,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                bytes_received=0,
                error_type="ConnectionRefused",
            )
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            await self.close()
            return RequestResult(
                ok=False,
                status_code=0,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                bytes_received=0,
                error_type="ConnectionReset",
            )
        except Exception as exc:
            await self.close()
            return RequestResult(
                ok=False,
                status_code=0,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                bytes_received=0,
                error_type=type(exc).__name__,
            )
