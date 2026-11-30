"""压测指标聚合、百分位计算与系统极限拐点诊断。"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from http_client import RequestResult


def percentile(sorted_values: List[float], pct: float) -> float:
    """基于已排序列表计算线性插值百分位。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


@dataclass
class StageSummary:
    """单个并发阶段的汇总指标。"""

    stage_index: int
    concurrency: int
    duration_s: float
    total_requests: int
    success_requests: int
    failed_requests: int
    error_rate_pct: float
    rps: float
    throughput_kbps: float
    total_bytes: int
    min_ms: float
    avg_ms: float
    p50_ms: float
    p90_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    status_codes: Dict[str, int] = field(default_factory=dict)
    errors: Dict[str, int] = field(default_factory=dict)
    stopped_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class LimitDiagnosis:
    """极限压测结论与拐点诊断。"""

    max_safe_concurrency: int
    peak_rps: float
    peak_rps_concurrency: int
    peak_throughput_kbps: float
    breaking_concurrency: Optional[int]
    breaking_reason: str
    bottleneck_hint: str
    recommendations: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def summarize_stage(
    stage_index: int,
    concurrency: int,
    duration_s: float,
    results: List[RequestResult],
    stopped_reason: str = "",
) -> StageSummary:
    """将单阶段原始请求结果聚合为 StageSummary。"""
    total = len(results)
    if total == 0:
        return StageSummary(
            stage_index=stage_index,
            concurrency=concurrency,
            duration_s=round(duration_s, 3),
            total_requests=0,
            success_requests=0,
            failed_requests=0,
            error_rate_pct=0.0,
            rps=0.0,
            throughput_kbps=0.0,
            total_bytes=0,
            min_ms=0.0,
            avg_ms=0.0,
            p50_ms=0.0,
            p90_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            max_ms=0.0,
            stopped_reason=stopped_reason,
        )

    latencies = sorted(r.latency_ms for r in results)
    success = sum(1 for r in results if r.ok)
    failed = total - success
    total_bytes = sum(r.bytes_received for r in results)

    status_counter: Counter[str] = Counter()
    error_counter: Counter[str] = Counter()
    for r in results:
        if r.status_code > 0:
            status_counter[str(r.status_code)] += 1
        if not r.ok and r.error_type:
            error_counter[r.error_type] += 1

    safe_dur = max(duration_s, 1e-6)
    return StageSummary(
        stage_index=stage_index,
        concurrency=concurrency,
        duration_s=round(duration_s, 3),
        total_requests=total,
        success_requests=success,
        failed_requests=failed,
        error_rate_pct=round((failed / total) * 100.0, 2),
        rps=round(total / safe_dur, 2),
        throughput_kbps=round((total_bytes / 1024.0) / safe_dur, 2),
        total_bytes=total_bytes,
        min_ms=round(latencies[0], 2),
        avg_ms=round(sum(latencies) / total, 2),
        p50_ms=round(percentile(latencies, 50), 2),
        p90_ms=round(percentile(latencies, 90), 2),
        p95_ms=round(percentile(latencies, 95), 2),
        p99_ms=round(percentile(latencies, 99), 2),
        max_ms=round(latencies[-1], 2),
        status_codes=dict(status_counter.most_common()),
        errors=dict(error_counter.most_common()),
        stopped_reason=stopped_reason,
    )


def diagnose_limits(
    stages: List[StageSummary],
    max_error_rate_pct: float,
    max_p95_ms: float,
) -> LimitDiagnosis:
    """分析各阶段曲线，识别最大安全并发、峰值 RPS 及瓶颈特征。"""
    if not stages:
        return LimitDiagnosis(
            max_safe_concurrency=0,
            peak_rps=0.0,
            peak_rps_concurrency=0,
            peak_throughput_kbps=0.0,
            breaking_concurrency=None,
            breaking_reason="无压测数据",
            bottleneck_hint="未收集到有效请求样本",
            recommendations=["请检查目标地址是否可达后重新执行压测。"],
        )

    peak_rps_stage = max(stages, key=lambda s: s.rps)
    peak_bw_stage = max(stages, key=lambda s: s.throughput_kbps)

    safe_stages = [
        s
        for s in stages
        if s.error_rate_pct <= max_error_rate_pct
        and (max_p95_ms <= 0 or s.p95_ms <= max_p95_ms)
        and s.total_requests > 0
    ]
    max_safe_conc = max((s.concurrency for s in safe_stages), default=0)

    breaking_stage = next((s for s in stages if s.stopped_reason), None)
    if breaking_stage is None:
        for s in stages:
            if s.error_rate_pct > max_error_rate_pct or (max_p95_ms > 0 and s.p95_ms > max_p95_ms):
                breaking_stage = s
                break

    if breaking_stage is not None:
        breaking_conc: Optional[int] = breaking_stage.concurrency
        breaking_reason = (
            breaking_stage.stopped_reason
            or f"并发 {breaking_stage.concurrency} 时错误率 {breaking_stage.error_rate_pct}% / P95 {breaking_stage.p95_ms}ms 超出阈值"
        )
    else:
        breaking_conc = None
        breaking_reason = "在测试并发上限内未触发熔断阈值，系统仍处于安全区间"

    # 根据错误类型和延迟曲线推断瓶颈
    all_errors: Counter[str] = Counter()
    for s in stages:
        all_errors.update(s.errors)

    recommendations: List[str] = []
    if all_errors.get("ConnectionRefused", 0) > 0:
        bottleneck_hint = "连接被拒绝（ConnectionRefused）：目标端口队列已满（backlog 溢出）或服务进程崩溃/触发限流。"
        recommendations.append("检查服务端 Listen Backlog（如 somaxconn / tcp_max_syn_backlog）及进程最大连接数配置。")
    elif all_errors.get("TimeoutError", 0) > 0:
        bottleneck_hint = "请求大量超时（TimeoutError）：后端处理线程耗尽、数据库/下游阻塞或带宽打满。"
        recommendations.append("排查慢查询、线程池/连接池大小，以及上游依赖耗时。")
    elif all_errors.get("ConnectionReset", 0) > 0:
        bottleneck_hint = "连接被重置（ConnectionReset）：网关/负载均衡主动断开连接或触发防火墙/WAF 限流。"
        recommendations.append("检查 Nginx/网关 keepalive_requests、最大连接限制与 WAF/云防火墙并发策略。")
    elif any(k.startswith("HTTP_5") for k in all_errors):
        bottleneck_hint = "服务端返回 5xx 错误：应用层过载、内存不足或上游服务不可用。"
        recommendations.append("查看服务端错误日志与 CPU/内存监控，评估水平扩容或增加熔断降级。")
    elif any(k.startswith("HTTP_429") or k.startswith("HTTP_403") for k in all_errors):
        bottleneck_hint = "触发限流/拦截（429/403）：服务端或 WAF 启用了频率限制。"
        recommendations.append("如需测试真实后端承载能力，请在白名单环境或关闭压测源限流后复测。")
    elif len(stages) >= 2 and stages[-1].rps < peak_rps_stage.rps * 0.9:
        bottleneck_hint = "出现明显吞吐下降拐点（Thrashing）：高并发下上下文切换或锁竞争加剧导致 RPS 回落。"
        recommendations.append(f"建议将线上并发/限流阈值控制在峰值拐点附近（约 {peak_rps_stage.concurrency} 并发）。")
    else:
        bottleneck_hint = "延迟随并发上升但错误率可控，尚未出现剧烈雪崩。"
        recommendations.append("若需继续探底，可提高 --max-concurrency 上限或延长单阶段持续时间。")

    if max_safe_conc > 0:
        recommendations.append(f"当前阈值下最大安全并发约为 {max_safe_conc}，建议预留 30% 安全冗余后作为线上限流基线。")

    return LimitDiagnosis(
        max_safe_concurrency=max_safe_conc,
        peak_rps=peak_rps_stage.rps,
        peak_rps_concurrency=peak_rps_stage.concurrency,
        peak_throughput_kbps=peak_bw_stage.throughput_kbps,
        breaking_concurrency=breaking_conc,
        breaking_reason=breaking_reason,
        bottleneck_hint=bottleneck_hint,
        recommendations=recommendations,
    )
