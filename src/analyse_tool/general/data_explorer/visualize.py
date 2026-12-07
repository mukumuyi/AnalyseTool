"""data_explorer の画面の骨組み（index.html）。

設定の `layout` から、行ごとに等分したグリッドとパネルを組み立てる。グラフの中身は
`static/explorer.js` が `/api/meta`・`/api/chart` を使って描く。値は `html.escape` でエスケープする。
"""

from __future__ import annotations

import html
from typing import Any


def _panel(cid: str, chart: dict[str, Any]) -> str:
    e = html.escape
    title = chart.get("title") or ""
    return (
        f'<section class="panel" id="panel-{e(cid)}" data-chart="{e(cid)}">'
        f'<div class="panel-title"><b>{e(cid)}</b> <span class="title">{e(title)}</span>'
        f'<span class="mark-info" id="mark-{e(cid)}"></span></div>'
        f'<details class="settings" open><summary>設定</summary>'
        f'<div class="settings-body" id="settings-{e(cid)}"></div></details>'
        f'<div class="notes" id="notes-{e(cid)}"></div>'
        f'<div class="chart-body chart-{e(chart.get("type", ""))}" id="body-{e(cid)}"></div>'
        f"</section>"
    )


def index_html(meta: dict[str, Any], token: str) -> str:
    """`meta`（`Explorer.meta()`）と POST 用のトークンから index.html を作る。"""
    e = html.escape
    charts = meta["config"]["charts"]
    rows = []
    for row in meta["config"]["layout"]:
        panels = "".join(_panel(cid, charts[cid]) for cid in row)
        rows.append(f'<div class="row" style="--cols:{len(row)}">{panels}</div>')
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="explorer-token" content="{e(token)}">
<title>データ探索画面</title>
<link rel="stylesheet" href="/static/explorer.css">
<script src="/static/plotly.min.js"></script>
</head>
<body>
<header class="page-header">
<h1>データ探索画面</h1>
<div class="page-tools" id="page-tools"></div>
</header>
<section class="panel data-panel" id="data-panel" aria-label="データの欄" hidden></section>
<main id="layout">
{"".join(rows)}
</main>
<script type="module" src="/static/explorer.js"></script>
</body>
</html>
"""
