from __future__ import annotations

import json
from pathlib import Path

from .metrics import Metrics, TradeRecord, EquityPoint


REPORT_DIR = Path("backtest_results")


def write_report(
    run_id: str,
    metrics: Metrics,
    equity: list[EquityPoint],
    trades: list[TradeRecord],
) -> Path:
    out_dir = REPORT_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "metrics.json").write_text(json.dumps(
        metrics.__dict__, indent=2, default=str,
    ))
    (out_dir / "trades.jsonl").write_text(
        "\n".join(json.dumps(t.__dict__, default=str) for t in trades)
    )
    (out_dir / "equity.csv").write_text(
        "ts,equity\n" + "\n".join(f"{p.ts},{p.equity}" for p in equity)
    )

    html = _render_html(metrics, equity, trades)
    html_path = out_dir / "report.html"
    html_path.write_text(html)
    return html_path


def _render_html(m: Metrics, equity: list[EquityPoint], trades: list[TradeRecord]) -> str:
    equity_js = json.dumps([
        {"ts": p.ts * 1000, "equity": p.equity} for p in equity
    ])
    trade_rows = "".join(
        f"<tr><td>{t.symbol}</td><td>{t.side}</td>"
        f"<td>{t.entry_price:.2f}</td><td>{t.exit_price:.2f}</td>"
        f"<td>{t.realized_pnl:+.2f}</td>"
        f"<td>{t.return_pct:+.2f}%</td>"
        f"<td>{int(t.holding_s / 60)}m</td></tr>"
        for t in trades[-200:]
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>perp_lab backtest report</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-neutral-950 text-neutral-100 font-mono p-6">
  <h1 class="text-2xl font-bold mb-6">perp_lab · backtest</h1>

  <div class="grid grid-cols-4 gap-3 mb-6">
    {_kv('Start equity',        f'${m.starting_equity:,.2f}')}
    {_kv('Final equity',        f'${m.final_equity:,.2f}')}
    {_kv('Total return',        f'{m.total_return_pct:+.2f}%')}
    {_kv('CAGR',                f'{m.cagr:+.2f}%')}
    {_kv('Sharpe',              f'{m.sharpe:.2f}')}
    {_kv('Sortino',             f'{m.sortino:.2f}')}
    {_kv('Max DD',              f'{m.max_drawdown_pct:.2f}%')}
    {_kv('Calmar',              f'{m.calmar:.2f}')}
    {_kv('Win rate',            f'{m.win_rate:.1f}%')}
    {_kv('Profit factor',       f'{m.profit_factor:.2f}')}
    {_kv('Avg win',             f'${m.avg_win_usd:.2f}')}
    {_kv('Avg loss',            f'${m.avg_loss_usd:.2f}')}
    {_kv('Num trades',          f'{m.num_trades}')}
    {_kv('Avg holding',         f'{int(m.avg_holding_s / 60)}m')}
    {_kv('Max DD duration',     f'{int(m.max_dd_duration_s / 86400)}d')}
  </div>

  <div class="bg-neutral-900 rounded p-4 mb-6 border border-neutral-800">
    <div class="text-xs text-neutral-500 mb-2">EQUITY CURVE</div>
    <canvas id="chart" height="100"></canvas>
  </div>

  <div class="bg-neutral-900 rounded p-4 border border-neutral-800">
    <div class="text-xs text-neutral-500 mb-2">LAST TRADES</div>
    <table class="w-full text-sm">
      <thead class="text-neutral-500 text-xs"><tr>
        <th class="text-left">sym</th><th>side</th><th>entry</th><th>exit</th>
        <th>pnl $</th><th>ret%</th><th>hold</th>
      </tr></thead>
      <tbody>{trade_rows}</tbody>
    </table>
  </div>

  <script>
    const data = {equity_js};
    new Chart(document.getElementById('chart'), {{
      type: 'line',
      data: {{
        labels: data.map(p => new Date(p.ts).toLocaleDateString()),
        datasets: [{{
          label: 'equity',
          data: data.map(p => p.equity),
          borderColor: '#60a5fa', tension: 0.1, pointRadius: 0,
        }}],
      }},
      options: {{
        plugins: {{ legend: {{ display: false }} }},
        scales: {{ y: {{ ticks: {{ color: '#888' }} }}, x: {{ ticks: {{ color: '#888' }} }} }},
      }},
    }});
  </script>
</body>
</html>
"""


def _kv(label: str, value: str) -> str:
    return (
        f'<div class="bg-neutral-900 rounded p-3 border border-neutral-800">'
        f'<div class="text-xs text-neutral-500">{label}</div>'
        f'<div class="text-lg font-bold">{value}</div></div>'
    )
