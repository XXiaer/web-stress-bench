"""WebStressBench：支持阶梯极限探测与极限报告生成的异步 HTTP 压测工具。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# 确保从任意工作目录运行都能导入同级模块
_BASE_DIR = Path(__file__).resolve().parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

from http_client import AsyncHttpConnection, RequestResult, TargetSpec
from metrics import StageSummary, diagnose_limits, summarize_stage
from report import generate_reports


async def run_stage(
    spec: TargetSpec,
    stage_index: int,
    concurrency: int,
    duration_s: float,
    timeout_s: float,
    keep_alive: bool,
) -> StageSummary:
    """运行单个并发阶段，返回阶段汇总指标。"""
    results: List[RequestResult] = []
    stop_event = asyncio.Event()

    async def worker() -> None:
        conn = AsyncHttpConnection(spec, timeout=timeout_s, keep_alive=keep_alive)
        try:
            while not stop_event.is_set():
                res = await conn.send_once()
                results.append(res)
        finally:
            await conn.close()

    start = time.perf_counter()
    tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
    await asyncio.sleep(duration_s)
    stop_event.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    actual_duration = time.perf_counter() - start

    return summarize_stage(
        stage_index=stage_index,
        concurrency=concurrency,
        duration_s=actual_duration,
        results=results,
    )


def _check_breaker(
    summary: StageSummary,
    max_error_rate_pct: float,
    max_p95_ms: float,
) -> str:
    """检查阶段结果是否触发极限熔断阈值。"""
    reasons: List[str] = []
    if summary.total_requests == 0:
        reasons.append("阶段内未完成任何请求")
    if summary.error_rate_pct > max_error_rate_pct:
        reasons.append(f"错误率 {summary.error_rate_pct:.2f}% > {max_error_rate_pct:.2f}%")
    if max_p95_ms > 0 and summary.p95_ms > max_p95_ms:
        reasons.append(f"P95 延迟 {summary.p95_ms:.2f}ms > {max_p95_ms:.2f}ms")
    return "；".join(reasons)


async def execute_benchmark(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """执行完整压测流程并生成极限报告。"""
    spec = TargetSpec.from_url(
        url=cfg["url"],
        method=cfg["method"],
        headers=cfg["headers"],
        body=cfg["body"].encode("utf-8") if isinstance(cfg["body"], str) else cfg["body"],
    )

    mode: str = cfg["mode"]
    stage_duration: float = float(cfg["stage_duration"])
    timeout_s: float = float(cfg["timeout"])
    keep_alive: bool = bool(cfg["keep_alive"])
    max_error_rate_pct: float = float(cfg["max_error_rate"])
    max_p95_ms: float = float(cfg["max_p95_ms"])

    if mode == "fixed":
        concurrency_plan = [int(cfg["concurrency"])]
    else:
        start_c = int(cfg["start_concurrency"])
        step_c = int(cfg["step"])
        max_c = int(cfg["max_concurrency"])
        if start_c <= 0 or step_c <= 0 or max_c < start_c:
            raise ValueError("阶梯并发参数无效：需满足 0 < start_concurrency <= max_concurrency 且 step > 0")
        concurrency_plan = list(range(start_c, max_c + 1, step_c))
        if concurrency_plan[-1] != max_c:
            concurrency_plan.append(max_c)

    print("=" * 78)
    print(f"WebStressBench 压测启动 | 目标: {cfg['url']} | 模式: {mode}")
    print(f"并发计划: {concurrency_plan} | 单阶段时长: {stage_duration}s | 超时: {timeout_s}s")
    print("=" * 78)

    stages: List[StageSummary] = []
    for idx, conc in enumerate(concurrency_plan, start=1):
        print(f"[阶段 {idx}/{len(concurrency_plan)}] 正在以 {conc} 并发压测 ({stage_duration}s)...", flush=True)
        summary = await run_stage(
            spec=spec,
            stage_index=idx,
            concurrency=conc,
            duration_s=stage_duration,
            timeout_s=timeout_s,
            keep_alive=keep_alive,
        )
        breaker_reason = _check_breaker(summary, max_error_rate_pct, max_p95_ms)
        if breaker_reason:
            summary.stopped_reason = f"触发熔断: {breaker_reason}"

        stages.append(summary)
        print(
            f"  -> 请求: {summary.total_requests:,} | RPS: {summary.rps:,.2f} | "
            f"错误率: {summary.error_rate_pct:.2f}% | P50: {summary.p50_ms:.1f}ms | "
            f"P95: {summary.p95_ms:.1f}ms | P99: {summary.p99_ms:.1f}ms"
        )
        if breaker_reason and mode == "step":
            print(f"  [!] {summary.stopped_reason}，停止继续加压。")
            break

    diagnosis = diagnose_limits(stages, max_error_rate_pct, max_p95_ms)
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(cfg["output_dir"]) / f"run_{run_id}"
    meta = {
        "url": cfg["url"],
        "method": cfg["method"],
        "mode": mode,
        "keep_alive": keep_alive,
        "timeout_s": timeout_s,
        "stage_duration_s": stage_duration,
        "max_error_rate_pct": max_error_rate_pct,
        "max_p95_ms": max_p95_ms,
        "run_id": run_id,
    }
    json_path, html_path = generate_reports(out_dir, meta, stages, diagnosis)

    print("=" * 78)
    print("极限压测结论:")
    print(f"  峰值 RPS        : {diagnosis.peak_rps:,.2f} req/s (@ {diagnosis.peak_rps_concurrency} 并发)")
    print(f"  最大安全并发    : {diagnosis.max_safe_concurrency}")
    print(f"  拐点/熔断并发   : {diagnosis.breaking_concurrency or '未触发'}")
    print(f"  瓶颈特征        : {diagnosis.bottleneck_hint}")
    print(f"  HTML 极限报告   : {html_path}")
    print(f"  JSON 原始数据   : {json_path}")
    print("=" * 78)

    return {
        "meta": meta,
        "diagnosis": diagnosis.to_dict(),
        "stages": [s.to_dict() for s in stages],
        "html_report": str(html_path),
        "json_report": str(json_path),
    }


def _parse_headers(header_list: Optional[List[str]]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for item in header_list or []:
        if ":" not in item:
            raise ValueError(f"Header 格式错误（应为 'Key: Value'）: {item!r}")
        k, v = item.split(":", 1)
        headers[k.strip()] = v.strip()
    return headers


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stress_bench.py",
        description="WebStressBench：异步阶梯极限压测工具（自动生成 HTML + JSON 极限报告）",
    )
    parser.add_argument("--config", help="JSON 配置文件路径（命令行参数会覆盖配置文件）")
    parser.add_argument("--url", help="目标 URL，例如 http://127.0.0.1:8000/api")
    parser.add_argument("--mode", choices=["step", "fixed"], default=None, help="压测模式：step（阶梯极限探测）或 fixed（固定并发）")
    parser.add_argument("--method", default=None, help="HTTP 方法（默认 GET）")
    parser.add_argument("--header", action="append", help="自定义请求头，如 'Authorization: Bearer xxx'，可重复传入")
    parser.add_argument("--body", default=None, help="请求体字符串（适用于 POST/PUT）")
    parser.add_argument("--concurrency", type=int, default=None, help="fixed 模式并发数（默认 50）")
    parser.add_argument("--start-concurrency", type=int, default=None, help="step 模式起始并发（默认 10）")
    parser.add_argument("--step", type=int, default=None, help="step 模式每轮递增并发数（默认 20）")
    parser.add_argument("--max-concurrency", type=int, default=None, help="step 模式最大并发上限（默认 200）")
    parser.add_argument("--stage-duration", type=float, default=None, help="每阶段持续秒数（默认 10）")
    parser.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数（默认 5.0）")
    parser.add_argument("--max-error-rate", type=float, default=None, help="熔断错误率阈值 %%（默认 10.0）")
    parser.add_argument("--max-p95-ms", type=float, default=None, help="熔断 P95 延迟阈值 ms，0 表示不限制（默认 3000）")
    parser.add_argument("--no-keepalive", action="store_true", help="禁用 HTTP Keep-Alive 连接复用")
    parser.add_argument("--output-dir", default=None, help="报告输出目录（默认项目下 reports/）")
    return parser


def load_config(args: argparse.Namespace) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "url": "",
        "mode": "step",
        "method": "GET",
        "headers": {},
        "body": "",
        "concurrency": 50,
        "start_concurrency": 10,
        "step": 20,
        "max_concurrency": 200,
        "stage_duration": 10.0,
        "timeout": 5.0,
        "max_error_rate": 10.0,
        "max_p95_ms": 3000.0,
        "keep_alive": True,
        "output_dir": str(_BASE_DIR / "reports"),
    }

    if args.config:
        file_cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        cfg.update(file_cfg)

    cli_overrides = {
        "url": args.url,
        "mode": args.mode,
        "method": args.method,
        "body": args.body,
        "concurrency": args.concurrency,
        "start_concurrency": args.start_concurrency,
        "step": args.step,
        "max_concurrency": args.max_concurrency,
        "stage_duration": args.stage_duration,
        "timeout": args.timeout,
        "max_error_rate": args.max_error_rate,
        "max_p95_ms": args.max_p95_ms,
        "output_dir": args.output_dir,
    }
    for k, v in cli_overrides.items():
        if v is not None:
            cfg[k] = v

    if args.header:
        merged_headers = dict(cfg.get("headers") or {})
        merged_headers.update(_parse_headers(args.header))
        cfg["headers"] = merged_headers

    if args.no_keepalive:
        cfg["keep_alive"] = False

    if not cfg.get("url"):
        raise ValueError("必须通过 --url 或 --config 指定目标 URL")

    return cfg


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        cfg = load_config(args)
        asyncio.run(execute_benchmark(cfg))
        return 0
    except KeyboardInterrupt:
        print("\n[!] 用户中断压测。")
        return 130
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
