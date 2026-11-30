"""压测报告生成器：输出结构化 JSON 与零依赖交互式 HTML 极限报告。"""

from __future__ import annotations

import html
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

from metrics import LimitDiagnosis, StageSummary


def _svg_line_chart(
    stages: List[StageSummary],
    series: List[Tuple[str, str, List[float]]],
    title: str,
    y_unit: str,
) -> str:
    """生成纯 SVG 折线图（无需外部 JS/CDN）。"""
    width = 640
    height = 260
    pad_l, pad_r, pad_t, pad_b = 58, 24, 34, 42
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_vals = [v for _, _, vals in series for v in vals]
    max_val = max(all_vals) if all_vals else 1.0
    if max_val <= 0:
        max_val = 1.0
    max_val *= 1.12

    n = len(stages)
    x_coords = [
        pad_l + (plot_w * i / max(n - 1, 1)) if n > 1 else pad_l + plot_w / 2
        for i in range(n)
    ]

    grid_lines: List[str] = []
    for step in range(5):
        frac = step / 4.0
        y = pad_t + plot_h * (1.0 - frac)
        val = max_val * frac
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="#263042" stroke-dasharray="3,3" stroke-width="1"/>'
        )
        grid_lines.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" '
            f'fill="#8b9bb4" font-size="11">{val:.1f}</text>'
        )

    x_labels: List[str] = []
    for i, s in enumerate(stages):
        x = x_coords[i]
        x_labels.append(
            f'<text x="{x:.1f}" y="{height - 14}" text-anchor="middle" '
            f'fill="#8b9bb4" font-size="11">{s.concurrency} 并发</text>'
        )

    paths: List[str] = []
    legends: List[str] = []
    legend_x = pad_l
    for label, color, vals in series:
        pts = []
        dots = []
        for i, v in enumerate(vals):
            x = x_coords[i]
            y = pad_t + plot_h * (1.0 - (v / max_val))
            pts.append(f"{x:.1f},{y:.1f}")
            dots.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.8" fill="{color}" '
                f'stroke="#0f172a" stroke-width="1.5">'
                f'<title>{html.escape(label)} @ {stages[i].concurrency} 并发: {v:.2f} {html.escape(y_unit)}</title>'
                f"</circle>"
            )
        if len(pts) >= 2:
            paths.append(
                f'<polyline fill="none" stroke="{color}" stroke-width="2.4" '
                f'stroke-linejoin="round" stroke-linecap="round" points="{" ".join(pts)}"/>'
            )
        paths.extend(dots)
        legends.append(
            f'<rect x="{legend_x}" y="8" width="12" height="12" rx="3" fill="{color}"/>'
            f'<text x="{legend_x + 18}" y="18" fill="#cbd5e1" font-size="12">{html.escape(label)}</text>'
        )
        legend_x += 18 + len(label) * 11 + 20

    return f"""
    <div class="chart-card">
      <div class="chart-title">{html.escape(title)} <span class="unit">({html.escape(y_unit)})</span></div>
      <svg viewBox="0 0 {width} {height}" class="chart-svg">
        {''.join(legends)}
        {''.join(grid_lines)}
        <line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{width - pad_r}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1.2"/>
        {''.join(x_labels)}
        {''.join(paths)}
      </svg>
    </div>
    """


def generate_reports(
    output_dir: Path,
    meta: Dict[str, Any],
    stages: List[StageSummary],
    diagnosis: LimitDiagnosis,
) -> Tuple[Path, Path]:
    """生成 report.json 与 report.html，返回二者的文件路径。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "report.json"
    html_path = output_dir / "report.html"

    payload = {
        "meta": meta,
        "diagnosis": diagnosis.to_dict(),
        "stages": [s.to_dict() for s in stages],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    total_reqs = sum(s.total_requests for s in stages)
    total_failed = sum(s.failed_requests for s in stages)
    overall_err_rate = round((total_failed / total_reqs) * 100.0, 2) if total_reqs else 0.0

    rps_chart = _svg_line_chart(
        stages,
        [("RPS (req/s)", "#38bdf8", [s.rps for s in stages])],
        "吞吐能力曲线（并发数 vs RPS）",
        "req/s",
    )
    latency_chart = _svg_line_chart(
        stages,
        [
            ("P50", "#34d399", [s.p50_ms for s in stages]),
            ("P95", "#fbbf24", [s.p95_ms for s in stages]),
            ("P99", "#f87171", [s.p99_ms for s in stages]),
        ],
        "响应延迟分布曲线（并发数 vs 毫秒）",
        "ms",
    )

    stage_rows: List[str] = []
    for s in stages:
        err_cls = "badge-danger" if s.error_rate_pct > meta["max_error_rate_pct"] else (
            "badge-warn" if s.error_rate_pct > 0 else "badge-ok"
        )
        codes_str = ", ".join(f"{k}: {v}" for k, v in s.status_codes.items()) or "-"
        errs_str = ", ".join(f"{k}: {v}" for k, v in s.errors.items()) or "-"
        note = html.escape(s.stopped_reason) if s.stopped_reason else "正常完成"
        stage_rows.append(
            f"""
            <tr>
              <td>#{s.stage_index}</td>
              <td><strong>{s.concurrency}</strong></td>
              <td>{s.duration_s}s</td>
              <td>{s.total_requests:,}</td>
              <td><strong>{s.rps:,.2f}</strong></td>
              <td>{s.throughput_kbps:,.2f} KB/s</td>
              <td><span class="badge {err_cls}">{s.error_rate_pct:.2f}%</span></td>
              <td>{s.avg_ms:.2f}</td>
              <td>{s.p50_ms:.2f}</td>
              <td>{s.p95_ms:.2f}</td>
              <td>{s.p99_ms:.2f}</td>
              <td>{s.max_ms:.2f}</td>
              <td class="mono">{html.escape(codes_str)}</td>
              <td class="mono">{html.escape(errs_str)}</td>
              <td>{note}</td>
            </tr>
            """
        )

    rec_items = "".join(f"<li>{html.escape(r)}</li>" for r in diagnosis.recommendations)
    breaking_text = (
        f"{diagnosis.breaking_concurrency} 并发"
        if diagnosis.breaking_concurrency is not None
        else "未触发熔断"
    )
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>WebStressBench 极限压测报告</title>
  <style>
    :root {{
      --bg: #0b1120;
      --panel: #111827;
      --panel-2: #1e293b;
      --border: #263244;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --ok: #34d399;
      --warn: #fbbf24;
      --danger: #f87171;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      line-height: 1.55;
    }}
    .container {{ max-width: 1380px; margin: 0 auto; }}
    .header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
      margin-bottom: 24px;
      padding-bottom: 18px;
      border-bottom: 1px solid var(--border);
    }}
    h1 {{ margin: 0 0 6px; font-size: 26px; letter-spacing: 0.3px; }}
    .subtitle {{ color: var(--muted); font-size: 13px; }}
    .meta-pills {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .pill {{
      background: var(--panel-2);
      border: 1px solid var(--border);
      padding: 5px 11px;
      border-radius: 999px;
      font-size: 12px;
      color: #cbd5e1;
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 14px;
      margin-bottom: 22px;
    }}
    .kpi-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
    }}
    .kpi-label {{ color: var(--muted); font-size: 12px; margin-bottom: 6px; }}
    .kpi-value {{ font-size: 24px; font-weight: 700; color: var(--accent); }}
    .kpi-sub {{ color: var(--muted); font-size: 12px; margin-top: 4px; }}
    .diagnosis-box {{
      background: linear-gradient(135deg, rgba(56,189,248,0.08), rgba(248,113,113,0.06));
      border: 1px solid #334155;
      border-radius: 12px;
      padding: 18px 20px;
      margin-bottom: 22px;
    }}
    .diagnosis-box h2 {{ margin: 0 0 10px; font-size: 17px; color: #f8fafc; }}
    .diagnosis-box p {{ margin: 6px 0; font-size: 14px; }}
    .diagnosis-box ul {{ margin: 8px 0 0 18px; padding: 0; font-size: 14px; color: #cbd5e1; }}
    .charts-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(520px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }}
    .chart-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
    }}
    .chart-title {{ font-size: 15px; font-weight: 600; margin-bottom: 10px; }}
    .chart-title .unit {{ color: var(--muted); font-weight: 400; font-size: 12px; }}
    .chart-svg {{ width: 100%; height: auto; display: block; }}
    .table-wrap {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow-x: auto;
    }}
    .table-header {{ padding: 14px 18px; border-bottom: 1px solid var(--border); font-weight: 600; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); white-space: nowrap; }}
    th {{ color: var(--muted); font-weight: 600; background: rgba(30,41,59,0.5); }}
    tr:hover td {{ background: rgba(56,189,248,0.04); }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
    }}
    .badge-ok {{ background: rgba(52,211,153,0.15); color: var(--ok); }}
    .badge-warn {{ background: rgba(251,191,36,0.15); color: var(--warn); }}
    .badge-danger {{ background: rgba(248,113,113,0.18); color: var(--danger); }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div>
        <h1>WebStressBench 极限压测报告</h1>
        <div class="subtitle">目标地址：{html.escape(meta["url"])} &nbsp;|&nbsp; 生成时间：{generated_at}</div>
      </div>
      <div class="meta-pills">
        <span class="pill">模式：{html.escape(meta["mode"])}</span>
        <span class="pill">方法：{html.escape(meta["method"])}</span>
        <span class="pill">Keep-Alive：{"开启" if meta["keep_alive"] else "关闭"}</span>
        <span class="pill">熔断阈值：错误率 &gt; {meta["max_error_rate_pct"]}% / P95 &gt; {meta["max_p95_ms"]}ms</span>
      </div>
    </div>

    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">峰值吞吐量 (Peak RPS)</div>
        <div class="kpi-value">{diagnosis.peak_rps:,.2f}</div>
        <div class="kpi-sub">出现在 {diagnosis.peak_rps_concurrency} 并发</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最大安全并发</div>
        <div class="kpi-value" style="color: var(--ok);">{diagnosis.max_safe_concurrency}</div>
        <div class="kpi-sub">满足错误率与 P95 阈值</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">系统拐点 / 熔断并发</div>
        <div class="kpi-value" style="color: var(--warn);">{breaking_text}</div>
        <div class="kpi-sub">触发极限保护或超阈值</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">峰值网络带宽</div>
        <div class="kpi-value">{diagnosis.peak_throughput_kbps:,.2f} KB/s</div>
        <div class="kpi-sub">下行响应吞吐</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">累计请求 / 总错误率</div>
        <div class="kpi-value">{total_reqs:,}</div>
        <div class="kpi-sub">失败 {total_failed:,} 次 ({overall_err_rate:.2f}%)</div>
      </div>
    </div>

    <div class="diagnosis-box">
      <h2>极限诊断与瓶颈分析</h2>
      <p><strong>拐点判定：</strong>{html.escape(diagnosis.breaking_reason)}</p>
      <p><strong>瓶颈特征：</strong>{html.escape(diagnosis.bottleneck_hint)}</p>
      <ul>{rec_items}</ul>
    </div>

    <div class="charts-grid">
      {rps_chart}
      {latency_chart}
    </div>

    <div class="table-wrap">
      <div class="table-header">各并发阶段明细指标（延迟单位：ms）</div>
      <table>
        <thead>
          <tr>
            <th>阶段</th>
            <th>并发数</th>
            <th>时长</th>
            <th>总请求</th>
            <th>RPS</th>
            <th>带宽</th>
            <th>错误率</th>
            <th>Avg</th>
            <th>P50</th>
            <th>P95</th>
            <th>P99</th>
            <th>Max</th>
            <th>状态码分布</th>
            <th>错误分布</th>
            <th>阶段状态</th>
          </tr>
        </thead>
        <tbody>
          {''.join(stage_rows)}
        </tbody>
      </table>
    </div>
  </div>
</body>
</html>
"""
    html_path.write_text(html_content, encoding="utf-8")
    return json_path, html_path
