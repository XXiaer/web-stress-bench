# WebStressBench — HTTP 极限压测与诊断报告工具

基于 Python `asyncio` 原生实现的零依赖异步 HTTP/1.1 压测工具，支持 **阶梯加压极限探测（Step Load）** 与 **固定并发稳态压测（Fixed Load）**，并自动生成 **单文件 HTML 可视化极限报告** 与 **JSON 原始指标数据**。

> **合规提示**：请仅在已获得明确授权的目标服务上执行压测。

## 核心特性

- **零外部依赖**：基于 Python 3.10+ 标准库 `asyncio` + `ssl`，开箱即用，支持 HTTP/HTTPS 与 Keep-Alive 连接复用。
- **阶梯极限探测（`step` 模式）**：从起始并发逐步加压，自动监控错误率与 P95 延迟阈值；触发熔断即精准定位系统拐点与最大安全并发。
- **自动极限诊断**：根据状态码分布、连接拒绝/超时/重置类型与吞吐回落曲线，自动输出瓶颈特征与优化建议。
- **零 CDN 单文件 HTML 报告**：内嵌纯 SVG 吞吐曲线与 P50/P95/P99 延迟曲线，离线即可在浏览器打开查看。

## 快速开始

### 1. 阶梯极限探测（推荐）

从 `10` 并发开始，每轮递增 `20` 并发，最高探测到 `200` 并发，每阶段持续 `10` 秒；当错误率超过 `10%` 或 P95 延迟超过 `3000ms` 时自动熔断：

```powershell
python F:\ai-projects\web-stress-bench\stress_bench.py `
  --url http://127.0.0.1:8000/ `
  --mode step `
  --start-concurrency 10 `
  --step 20 `
  --max-concurrency 200 `
  --stage-duration 10 `
  --max-error-rate 10 `
  --max-p95-ms 3000
```

### 2. 固定并发压测

```powershell
python F:\ai-projects\web-stress-bench\stress_bench.py `
  --url http://127.0.0.1:8000/api/health `
  --mode fixed `
  --concurrency 100 `
  --stage-duration 15
```

### 3. 使用配置文件 + POST 请求

```powershell
python F:\ai-projects\web-stress-bench\stress_bench.py `
  --config F:\ai-projects\web-stress-bench\config.example.json `
  --method POST `
  --header "Content-Type: application/json" `
  --body '{"ping":1}'
```

## 输出产物

每次运行会在 `reports/run_<时间戳>/` 下生成：
- `report.html`：包含 KPI 概览、极限诊断结论、SVG 曲线图与分阶段明细表的可视化报告。
- `report.json`：结构化原始指标，方便导入脚本或二次分析。
