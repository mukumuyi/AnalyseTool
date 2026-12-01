// data_explorer の画面（設定欄・描画・イベント）。状態遷移は explorer_core.js の純粋関数に任せる。
// 仕様: .steering/20261127-data-explorer/design.md「画面（ブラウザ側）」「各グラフの見せ方」。
import * as core from "./explorer_core.js";

const token = document.querySelector('meta[name="explorer-token"]').content;
let meta = null;
let state = null;
const seq = {}; // グラフごとの要求の連番（古い応答は捨てる）
const view = {}; // グラフごとの描画中のカテゴリ（クリック → 値の対応）
const lastBarClick = {}; // グラフごとの、最後に棒をクリックした時刻

const TYPE_LABELS = { bar: "棒", line: "折れ線", pareto: "パレート図", flow: "前後工程", table: "テーブル", gantt: "ガント" };
const SORT_LABELS = { value: "値の降順", name: "名前の昇順", absdiff: "差の絶対値の降順" };
const AGG_LABELS = { count: "件数", sum: "合計", mean: "平均" };

// ---------------------------------------------------------------------------
// 共通
// ---------------------------------------------------------------------------

function isDark() {
  const t = document.documentElement.dataset.theme;
  if (t === "dark") return true;
  if (t === "light") return false;
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}
function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
function palette() {
  return isDark() ? core.DARK_PALETTE : core.LIGHT_PALETTE;
}
function diffColor() {
  return isDark() ? "#9887ef" : "#ab63fa";
}
function el(tag, attrs = {}, text) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else e.setAttribute(k, v);
  }
  if (text !== undefined) e.textContent = text;
  return e;
}
function valueKey(v) {
  return v === null || v === undefined ? "\u0000null" : `${typeof v}:${String(v)}`;
}
function labelOf(v) {
  return v === null || v === undefined ? "(NULL)" : String(v);
}
async function post(url, body) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Explorer-Token": token },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}
function pageMessage(text) {
  const box = document.getElementById("page-message");
  if (box) box.textContent = text || "";
}

// ---------------------------------------------------------------------------
// 状態の更新と再描画
// ---------------------------------------------------------------------------

function apply(op) {
  const res = core.applyOp(state, meta, op);
  if (res.rejected) {
    pageMessage(res.rejected);
    renderSettings(op.chart);
    return;
  }
  pageMessage("");
  state = res.state;
  renderSettings(op.chart);
  refresh(core.affectedCharts(state.charts, op.chart));
}

function refresh(ids) {
  window.__explorerPending = (window.__explorerPending || 0) + ids.length;
  for (const id of ids) {
    seq[id] = (seq[id] || 0) + 1;
    const mine = seq[id];
    const req = core.buildChartRequest(state, id);
    post("/api/chart", req)
      .then((resp) => (mine === seq[id] ? draw(id, resp) : null))
      .catch((e) => (mine === seq[id] ? draw(id, { error: `通信に失敗しました: ${e.message}` }) : null))
      .finally(() => {
        window.__explorerPending -= 1;
      });
  }
}

function drawn(id) {
  window.dispatchEvent(new CustomEvent("explorer:drawn", { detail: { id } }));
}

// ---------------------------------------------------------------------------
// 設定欄
// ---------------------------------------------------------------------------

function select(label, options, value, onChange, disabled = false) {
  const wrap = el("label", {}, label + " ");
  const s = el("select");
  for (const [v, text] of options) {
    const o = el("option", { value: v }, text);
    s.appendChild(o);
  }
  s.value = value;
  s.disabled = disabled;
  s.addEventListener("change", () => onChange(s.value));
  wrap.appendChild(s);
  return wrap;
}

/** 複数選択の欄（Ctrl＋クリックで複数選ぶ）。先頭の「なし」だけを選ぶと空のリストになる。 */
function multiSelect(label, options, values, onChange) {
  const wrap = el("label", {}, label + " ");
  const s = el("select", { multiple: "", title: "Ctrl＋クリックで複数選べます（複数選ぶと AND）" });
  s.size = Math.min(options.length, 3);
  const chosen = new Set(values);
  for (const [v, text] of options) {
    const o = el("option", { value: v }, text);
    o.selected = v === "" ? chosen.size === 0 : chosen.has(v);
    s.appendChild(o);
  }
  s.addEventListener("change", () =>
    onChange([...s.selectedOptions].map((o) => o.value).filter((v) => v !== "")),
  );
  wrap.appendChild(s);
  return wrap;
}

function numberInput(label, value, onChange) {
  const wrap = el("label", {}, label + " ");
  const i = el("input", { type: "number", min: "1", step: "1" });
  i.value = String(value);
  i.addEventListener("change", () => onChange(i.value, i));
  wrap.appendChild(i);
  return wrap;
}

function renderSettings(id) {
  const box = document.getElementById(`settings-${id}`);
  if (!box) return;
  box.replaceChildren();
  const c = state.charts[id];
  const cols = core.allowedColumns(meta, c.data).map(([n]) => n);
  box.appendChild(
    select("種類", Object.entries(TYPE_LABELS), c.type, (v) => apply({ type: "setType", chart: id, value: v })),
  );
  box.appendChild(
    select("データ", Object.keys(meta.schema).map((n) => [n, n]), c.data, (v) =>
      apply({ type: "setData", chart: id, value: v }),
    ),
  );
  if (c.type !== "table") {
    if (c.type === "gantt") renderGanttSettings(box, id, c);
    else box.appendChild(select("横軸", cols.map((n) => [n, n]), c.x, (v) => apply({ type: "setX", chart: id, value: v })));
    const colorCols = cols.filter((n) => core.colorUsable(meta, c.data, n));
    box.appendChild(
      select("色分け", [["", "なし"], ...colorCols.map((n) => [n, n])], c.color || "", (v) =>
        apply({ type: "setColor", chart: id, value: v || null }),
      ),
    );
  }
  const refOptions = Object.entries(state.charts)
    .filter(([cid, rc]) => cid !== id && ["bar", "line", "pareto"].includes(rc.type))
    .map(([cid, rc]) => [cid, `${cid} ${rc.title || ""}`.trim()]);
  box.appendChild(
    multiSelect("参照", [["", "なし"], ...refOptions], c.ref || [], (refs) =>
      apply({ type: "setRef", chart: id, value: refs }),
    ),
  );
  const selectable = core.diffSelectable(meta, c);
  if (c.type === "bar") {
    const sorts = Object.entries(SORT_LABELS).filter(([k]) => k !== "absdiff" || (selectable && c.diff));
    box.appendChild(
      select("並び", sorts, core.effectiveSort(meta, c), (v) => apply({ type: "setSort", chart: id, value: v })),
    );
  }
  if (["bar", "pareto", "flow"].includes(c.type)) {
    const wrap = el("label", {}, "差 ");
    const cb = el("input", { type: "checkbox" });
    cb.checked = !!(c.diff && selectable);
    cb.disabled = !selectable;
    cb.addEventListener("change", () => apply({ type: "setDiff", chart: id, value: cb.checked }));
    wrap.appendChild(cb);
    box.appendChild(wrap);
  }
  if (c.type === "bar" || c.type === "pareto") {
    box.appendChild(
      numberInput("上位", c.top_n ?? 30, (v, input) => {
        const n = core.validateTopN(v, c.top_n ?? 30);
        input.value = String(n);
        if (n !== c.top_n) apply({ type: "setTopN", chart: id, value: n });
      }),
    );
  }
  if (c.type === "flow") {
    box.appendChild(
      numberInput("前後の工程数", c.steps ?? 5, (v, input) => {
        const n = core.validateSteps(v, c.steps ?? 5);
        input.value = String(n);
        if (n !== c.steps) apply({ type: "setSteps", chart: id, value: n });
      }),
    );
  }
  if (c.type !== "table" && c.type !== "gantt") {
    const numeric = core
      .allowedColumns(meta, c.data)
      .filter(([, t]) => core.isNumericType(t))
      .map(([n]) => n);
    const agg = c.agg || "count";
    box.appendChild(
      select("縦軸", Object.entries(AGG_LABELS), agg, (v) => {
        if (v === "count") apply({ type: "setAgg", chart: id, value: "count" });
        else if (numeric.length) apply({ type: "setAgg", chart: id, value: v, column: c.agg_column || numeric[0] });
        else renderSettings(id);
      }),
    );
    if (agg !== "count") {
      box.appendChild(
        select("列", numeric.map((n) => [n, n]), c.agg_column || "", (v) =>
          apply({ type: "setAggColumn", chart: id, value: v }),
        ),
      );
    }
  }
  if (["bar", "pareto"].includes(c.type)) {
    box.appendChild(select("配置", [["group", "横並び"], ["stack", "積み上げ"]], c.bar_mode || "group", (value) =>
      apply({ type: "setBarMode", chart: id, value }),
    ));
  }
}

function renderGanttSettings(box, id, chart) {
  const columns = core.allowedColumns(meta, chart.data);
  const gantt = chart.gantt;
  for (const [role, label] of Object.entries(core.GANTT_ROLES)) {
    const options = columns.filter(([, type]) => !["start", "end"].includes(role) || core.isDatetimeType(type));
    box.appendChild(select(label, [["", role === "mask" ? "なし" : "選択"], ...options.map(([name]) => [name, name])],
      options.some(([name]) => name === gantt[role]) ? gantt[role] : "", value =>
        apply({ type: "setGanttColumn", chart: id, column: role, value })));
  }
  const lanes = [["equipment", "設備別"], ["lot", "ロット別"]];
  const mask = core.ganttMaskAvailable(meta, chart);
  if (mask) lanes.push(["mask", "マスク別"]);
  box.appendChild(select("表示単位", lanes, gantt.lane === "mask" && !mask ? "equipment" : gantt.lane, value =>
    apply({ type: "setGanttLane", chart: id, value })));
  const limit = gantt.lane_limit ?? core.GANTT_DEFAULT_LANE_LIMIT;
  box.appendChild(numberInput("最大レーン数", limit, (value, input) => {
    const next = input.valueAsNumber;
    if (!input.checkValidity() || !Number.isSafeInteger(next) || next < 1) {
      input.value = String(limit);
    } else if (next !== limit) {
      apply({ type: "setGanttLaneLimit", chart: id, value: next });
    }
  }));
}

// ---------------------------------------------------------------------------
// 描画
// ---------------------------------------------------------------------------

// container 基準の下端凡例は Plotly が高さを予約するため、回転した目盛りや軸名と重ならない。
function chartLegend(c, width) {
  const title = { text: core.escapeLabel(c.color || "") };
  if (c.type === "pareto" || width < 420) {
    return { title, orientation: "h", x: 0, yref: "container", y: 0, yanchor: "bottom" };
  }
  return { title, orientation: "v", x: 1.02, y: 1 };
}

function baseLayout(id, c) {
  const grid = cssVar("--grid");
  const agg = c.agg || "count";
  const yTitle = agg === "count" ? "件数" : `${c.agg_column}（${AGG_LABELS[agg]}）`;
  return {
    margin: { l: 48, r: 12, t: 28, b: 48 },
    paper_bgcolor: cssVar("--surface-1"),
    plot_bgcolor: cssVar("--plot-bg"),
    font: { color: cssVar("--text-primary"), size: 12 },
    legend: chartLegend(c, document.getElementById(`body-${id}`).clientWidth),
    xaxis: {
      title: { text: core.escapeLabel(c.x), standoff: 8 },
      gridcolor: grid, linecolor: grid, zerolinecolor: grid, automargin: true,
      tickangle: c.type === "flow" ? -35 : (c.x_tick_angle ?? 0),
    },
    yaxis: {
      title: { text: core.escapeLabel(yTitle), standoff: 8 },
      gridcolor: grid, linecolor: grid, zerolinecolor: grid, automargin: true,
    },
    hoverlabel: { namelength: -1 },
  };
}
const PLOT_CONFIG = { displayModeBar: false, responsive: true };

function setNotes(id, resp) {
  const box = document.getElementById(`notes-${id}`);
  box.replaceChildren();
  for (const n of state.clientNotes[id] || []) box.appendChild(el("div", {}, n));
  for (const n of resp.notes || []) box.appendChild(el("div", {}, n));
  if (resp.error) box.appendChild(el("div", { class: "error" }, resp.error));
  document.getElementById(`mark-${id}`).textContent = core.markingLabel(state.marks[id]);
}

// Plotly のグラフを外す（purge でイベントの登録も外れるので、次に描くときに登録し直す）
function resetPlot(body) {
  if (window.Plotly) {
    const gantt = body.querySelector(".gantt-plot");
    if (gantt) window.Plotly.purge(gantt);
    window.Plotly.purge(body);
  }
  body.classList.remove("js-plotly-plot");
  body.dataset.bound = "";
}

function showText(body, cls, text) {
  resetPlot(body);
  body.replaceChildren(el("div", { class: cls }, text));
}

function draw(id, resp) {
  const body = document.getElementById(`body-${id}`);
  const c = state.charts[id];
  // className を丸ごと書き換えると Plotly の js-plotly-plot も消えるので、種類のクラスだけを付け外しする
  for (const t of Object.keys(TYPE_LABELS)) body.classList.toggle(`chart-${t}`, t === c.type);
  setNotes(id, resp);
  view[id] = null;
  if (resp.error) {
    showText(body, "chart-error", resp.error);
    drawn(id);
    return;
  }
  if (resp.message) {
    showText(body, "chart-message", resp.message);
    drawn(id);
    return;
  }
  if (resp.kind === "table") {
    drawTable(id, body, c, resp);
    drawn(id);
    return;
  }
  if (resp.empty && !(resp.kind === "line" && resp.x && resp.x.length)) {
    showText(body, "chart-message", "該当データなし");
    drawn(id);
    return;
  }
  if (resp.kind === "gantt") {
    drawGantt(id, body, c, resp);
    return;
  }
  if (!body.classList.contains("js-plotly-plot")) {
    const gantt = body.querySelector(".gantt-plot");
    if (gantt) window.Plotly.purge(gantt);
    body.replaceChildren();
    body.dataset.bound = "";
  }
  let fig;
  if (resp.kind === "category") fig = categoryFigure(id, c, resp);
  else if (resp.kind === "flow") fig = flowFigure(id, c, resp);
  else fig = lineFigure(id, c, resp);
  window.Plotly.react(body, fig.data, fig.layout, PLOT_CONFIG).then(() => {
    bindEvents(id, body);
    drawn(id);
  });
}

function ganttTime(value) {
  const fraction = value.split(".")[1]?.slice(3);
  return Date.parse(value + "Z") + (fraction ? Number("0." + fraction) : 0);
}

function ganttFigure(id, chart, resp) {
  const groups = resp.lanes.map(() => []);
  for (const interval of resp.intervals) groups[interval.lane].push(interval);
  const layout = baseLayout(id, chart);
  const colors = seriesColorFn(chart, resp);
  const traces = new Map();
  const makeTrace = (label, color) => ({
      type: "bar", orientation: "h", name: core.escapeLabel(label),
      x: [], base: [], y: [], width: 0.76, customdata: [], hovertext: [],
      marker: { color },
      ...(resp.hover_columns.length
        ? { hovertemplate: "%{hovertext}<extra></extra>" }
        : { hoverinfo: "skip" }),
  });
  for (const series of resp.series.length ? resp.series : [{ value: null, label: "" }]) {
    traces.set(valueKey(series.value), makeTrace(series.label, colors(series.value)));
  }
  let other;
  let row = 0;
  const tickvals = groups.map((intervals, lane) => {
    const ends = [];
    for (const interval of intervals) {
      const start = ganttTime(interval.start);
      const end = ganttTime(interval.end);
      let slot = ends.findIndex(previousEnd => previousEnd <= start);
      if (slot === -1) slot = ends.length;
      ends[slot] = end;
      const trace = traces.get(valueKey(interval.series)) || (other ??= makeTrace("その他", core.OTHER_SERIES_COLOR));
      const lines = resp.hover_columns.map((name, i) => `${name}: ${interval.hover[i]}`);
      trace.x.push(Math.max(end - start, 0.001));
      trace.base.push(start);
      trace.y.push(row + slot);
      const fallback = `${resp.lanes[lane].label} ${interval.start}〜${interval.end}`;
      trace.customdata.push(lines.length ? lines.join(" · ") : fallback);
      trace.hovertext.push(lines.map(core.escapeLabel).join("<br>"));
    }
    const center = row + (ends.length - 1) / 2;
    row += ends.length;
    return center;
  });
  layout.height = 104 + Math.max(5, row) * 24;
  layout.barmode = "overlay";
  layout.showlegend = resp.series.length > 0;
  layout.hovermode = "closest";
  layout.dragmode = "zoom";
  Object.assign(layout.xaxis, { type: "date", title: { text: "時刻" } });
  if (resp.range) layout.xaxis.range = resp.range;
  Object.assign(layout.yaxis, {
    type: "linear", range: [row - 0.5, -0.5], fixedrange: true, tickmode: "array",
    tickvals, ticktext: resp.lanes.map(lane => core.escapeLabel(lane.label)),
    title: { text: { equipment: "設備", lot: "ロット", mask: "マスク" }[resp.lane] },
  });
  const data = [...traces.values()].filter(trace => trace.x.length);
  if (other) data.push(other);
  return { data, layout };
}

function bindGanttPoints(plot, showDetails) {
  const visible = plot._fullData.filter(trace => trace.visible === true);
  plot.querySelectorAll(".bars.trace").forEach((trace, i) => {
    trace.querySelectorAll(".point path").forEach((point, j) => {
      const value = visible[i]?.customdata[j];
      if (value === undefined) return;
      point.setAttribute("tabindex", "0");
      point.setAttribute("aria-label", value);
      point.onfocus = () => showDetails(value);
    });
  });
}

function drawGantt(id, body, chart, resp) {
  let plot = body.querySelector(".gantt-plot");
  let details = body.querySelector(".gantt-details");
  if (!plot) {
    resetPlot(body);
    plot = el("div", { class: "gantt-plot" });
    details = el("div", { class: "gantt-details", role: "status" });
    details.hidden = true;
    body.replaceChildren(details, plot);
  }
  details.hidden = true;
  details.textContent = "";
  const showDetails = value => {
    if (!value) return;
    details.textContent = value;
    details.hidden = false;
  };
  const figure = ganttFigure(id, chart, resp);
  plot.ganttFigure = figure;
  window.Plotly.react(plot, figure.data, figure.layout, PLOT_CONFIG).then(() => {
    if (plot.ganttFigure !== figure || !plot.isConnected) return;
    if (plot.dataset.bound !== "1") {
      plot.dataset.bound = "1";
      plot.on("plotly_click", ev => showDetails(ev.points[0]?.customdata));
      plot.on("plotly_afterplot", () => bindGanttPoints(plot, showDetails));
    }
    bindGanttPoints(plot, showDetails);
    drawn(id);
  });
}

function seriesColorFn(c, resp) {
  const single = resp.series.length === 1 && resp.series[0].value === null;
  if (!c.color || single) {
    return () => palette()[0];
  }
  const map = core.seriesColors(meta, c.data, c.color, palette());
  return (v) => map.get(v);
}

function markedKeys(id) {
  const m = state.marks[id];
  return m && m.values ? new Set(m.values.map(valueKey)) : null;
}

function categoryTraces(id, c, resp, cats, xs, useMarks = true, hoverLabels = null) {
  const colorOf = seriesColorFn(c, resp);
  const marked = useMarks ? markedKeys(id) : null;
  const opacity = useMarks
    ? cats.map((cat) => (marked && !marked.has(valueKey(cat.value)) ? 0.35 : 1))
    : 1;
  const outline = {
    color: useMarks
      ? cats.map((cat) => (marked && marked.has(valueKey(cat.value)) ? cssVar("--text-primary") : "rgba(0,0,0,0)"))
      : "rgba(0,0,0,0)",
    width: 2,
  };
  const labels = hoverLabels
    ? hoverLabels.map(core.escapeLabel)
    : cats.map((cat) => core.escapeLabel(cat.label));
  const traces = resp.series.map((s, i) => ({
    type: "bar",
    name: core.escapeLabel(s.value === null && resp.series.length === 1 ? AGG_LABELS[c.agg || "count"] : s.label),
    x: xs,
    y: cats.map((cat) => cat.values[i]),
    customdata: labels,
    hovertemplate: "%{customdata}<br>%{fullData.name}: %{y}<extra></extra>",
    marker: { color: colorOf(s.value), opacity, line: outline },
  }));
  if (c.bar_mode !== "stack" && c.diff && resp.diff_available && cats.some((cat) => cat.diff !== null && cat.diff !== undefined)) {
    const order = c.diff_order || resp.series.map(s => s.label);
    const name = order.length === 2 ? `差（${order[0]}−${order[1]}）` : "差";
    traces.push({
      type: "bar",
      name: core.escapeLabel(name),
      x: xs,
      y: cats.map((cat) => cat.diff),
      customdata: labels,
      hovertemplate: "%{customdata}<br>差: %{y}<extra></extra>",
      marker: { color: diffColor(), opacity, line: outline },
    });
  }
  return traces;
}

// 各符号を独立した凡例にし、同じ x 軸のカテゴリ中心に絶対差を置く。
function differenceParetoTraces(id, resp) {
  const indices = resp.diff_order.map(value => resp.series.findIndex(s => s.value === value));
  const names = indices.map(i => core.escapeLabel(resp.series[i].label));
  const signs = [
    { sign: 1, name: names[0] + "が多い", color: isDark() ? "#ff8580" : "#bf3935" },
    { sign: -1, name: names[1] + "が多い", color: isDark() ? "#79b5ff" : "#265eac" },
    { sign: 0, name: "同数", color: core.OTHER_SERIES_COLOR },
  ];
  const marked = markedKeys(id);
  return signs.flatMap(({ sign, name, color }) => {
    const xs = resp.categories.flatMap((cat, i) =>
      Number.isFinite(cat.diff) && Math.sign(cat.diff) === sign ? [i] : []);
    if (!xs.length && sign === 0) return [];
    const cats = xs.map(i => resp.categories[i]);
    // 該当カテゴリがなくても、正負の色と系列の対応を凡例に残す。
    return [{
      type: "bar", name, x: xs.length ? xs : [null], y: xs.length ? cats.map(cat => Math.abs(cat.diff)) : [null],
      width: 0.8, showlegend: sign !== 0,
      customdata: cats.map(cat => [
        core.escapeLabel(cat.label), ...indices.map(i => cat.values[i]),
        cat.diff > 0 ? "+" + cat.diff : String(cat.diff),
      ]),
      hovertemplate: "%{customdata[0]}<br>" + names[0] + ": %{customdata[1]}<br>" +
        names[1] + ": %{customdata[2]}<br>差: %{customdata[3]}<extra></extra>",
      marker: {
        color, opacity: cats.map(cat => !marked || marked.has(valueKey(cat.value)) ? 1 : 0.35),
        line: {
          color: cats.map(cat => marked?.has(valueKey(cat.value)) ? cssVar("--text-primary") : "transparent"),
          width: 2,
        },
      },
    }];
  });
}

function tickAxis(layout, xs, texts) {
  layout.xaxis.tickmode = "array";
  layout.xaxis.tickvals = xs;
  layout.xaxis.ticktext = texts.map((t) => core.escapeLabel(core.shortLabel(t)));
  layout.xaxis.range = [-0.5, xs.length - 0.5];
}

function categoryFigure(id, c, resp) {
  const cats = resp.categories;
  const xs = cats.map((_, i) => i);
  view[id] = cats.map((cat) => cat.value);
  const layout = baseLayout(id, c);
  layout.barmode = c.bar_mode || "group";
  layout.bargap = 0.2;
  tickAxis(layout, xs, cats.map((cat) => cat.label));
  const diffPareto = c.type === "pareto" && c.diff && c.bar_mode !== "stack" && resp.diff_order?.length === 2;
  const data = diffPareto ? differenceParetoTraces(id, resp) : categoryTraces(id, c, resp, cats, xs);
  if (diffPareto) {
    layout.barmode = "overlay";
    layout.yaxis.title.text = "絶対差（" + layout.yaxis.title.text + "）";
  }
  if (resp.cumulative || diffPareto) {
    layout.yaxis2 = {
      overlaying: "y", side: "right", range: [0, 100], ticksuffix: "%",
      title: { text: "累積構成比", standoff: 8 }, showgrid: false, automargin: true,
    };
    layout.shapes = [{
      type: "line", xref: "paper", x0: 0, x1: 1, yref: "y2", y0: 80, y1: 80,
      layer: "below", line: { color: cssVar("--text-secondary"), dash: "dash" },
    }];
    layout.annotations = [{
      text: "80%", xref: "paper", x: 1, xanchor: "right", yref: "y2", y: 80,
      yanchor: "bottom", showarrow: false,
    }];
  }
  if (resp.cumulative) {
    const lineColor = diffPareto ? cssVar("--text-primary") : palette()[resp.series.length % palette().length];
    data.push({
      type: "scatter",
      mode: "lines+markers",
      name: "累積構成比",
      x: xs,
      y: resp.cumulative,
      yaxis: "y2",
      customdata: cats.map((cat) => core.escapeLabel(cat.label)),
      hovertemplate: "%{customdata}<br>累積 %{y:.1f}%<extra></extra>",
      cliponaxis: false,
      line: { color: lineColor, width: 2 },
      marker: { size: 6, color: lineColor },
      meta: "cumulative",
    });
  }
  if (resp.others) {
    layout.annotations = [
      ...(layout.annotations || []),
      { text: `他 ${resp.others}件`, xref: "paper", yref: "paper", x: 1, y: 1.12, xanchor: "right", showarrow: false },
    ];
  }
  return { data, layout };
}

function flowFigure(id, c, resp) {
  const cats = resp.categories;
  const xs = cats.map((_, i) => i);
  view[id] = null; // 前後工程はマーキングできない
  const layout = baseLayout(id, c);
  layout.barmode = "group";
  const texts = cats.map((cat) => {
    const off = cat.offset;
    const sign = off > 0 ? "+" : off < 0 ? "−" : "";
    return `${sign}${Math.abs(off)} ${cat.label}`;
  });
  tickAxis(layout, xs, texts);
  const zero = cats.map((cat, i) => (cat.offset === 0 ? i : -1)).filter((i) => i >= 0);
  if (zero.length) {
    layout.shapes = [
      {
        type: "rect", xref: "x", yref: "paper", layer: "below", line: { width: 0 },
        x0: zero[0] - 0.5, x1: zero[zero.length - 1] + 0.5, y0: 0, y1: 1, fillcolor: cssVar("--band"),
      },
    ];
  }
  const data = categoryTraces(id, c, resp, cats, xs, false, texts);
  return { data, layout };
}

function lineFigure(id, c, resp) {
  const layout = baseLayout(id, c);
  layout.dragmode = "select";
  layout.selectdirection = "h";
  layout.hovermode = "x unified";
  const colorOf = seriesColorFn(c, resp);
  const datetime = core.markKind(meta, c) === "range";
  let xs = resp.x;
  if (datetime) {
    layout.xaxis.type = "date";
    layout.xaxis.tickformat = "%Y-%m-%d";
    layout.xaxis.dtick = 86400000 * Math.max(1, Math.ceil(resp.x.length / 15));
  } else {
    view[id] = resp.x;
    xs = resp.x.map((_, i) => i);
    tickAxis(layout, xs, resp.x.map(labelOf));
  }
  const data = resp.series.map((s) => ({
    type: "scatter",
    mode: "lines+markers",
    name: core.escapeLabel(s.value === null && !c.color ? AGG_LABELS[c.agg || "count"] : s.label),
    x: xs,
    y: s.y,
    line: { color: colorOf(s.value), width: 2 },
    marker: { size: 8, color: colorOf(s.value) },
  }));
  const m = state.marks[id];
  if (datetime && m && m.start) {
    layout.shapes = [
      {
        type: "rect", xref: "x", yref: "paper", layer: "below", line: { width: 0 },
        x0: `${m.start} 00:00`, x1: `${m.end} 23:59`, y0: 0, y1: 1, fillcolor: cssVar("--band"),
      },
    ];
  }
  return { data, layout };
}

function drawTable(id, body, c, resp) {
  // 入力中の再集計では見出しの DOM を残し、フォーカス・選択範囲・横スクロールを保つ。
  let table = body.querySelector("table.data");
  const columnKey = JSON.stringify(resp.columns);
  if (!table || table.dataset.columns !== columnKey) {
    resetPlot(body);
    const total = el("div", { class: "table-total" });
    table = el("table", { class: "data" });
    table.dataset.columns = columnKey;
    const head = table.createTHead().insertRow();
    for (const column of resp.columns) {
      const th = el("th", { scope: "col" });
      const button = el("button", { type: "button", title: column + "で並べ替え" });
      button.addEventListener("click", () => apply({ type: "cycleTableSort", chart: id, column }));
      const input = el("input", { type: "search", placeholder: "絞り込み", "aria-label": column + "で絞り込み" });
      input.addEventListener("input", () => apply({ type: "setTableFilter", chart: id, column, value: input.value }));
      th.append(button, input);
      head.appendChild(th);
    }
    table.createTBody();
    body.replaceChildren(total, table);
  }
  const filtered = Object.keys(c.table_filters || {}).length > 0;
  body.querySelector(".table-total").textContent = (filtered ? "該当行数 " : "総行数 ") + resp.total + "（先頭1,000行まで表示）";
  for (const [i, column] of resp.columns.entries()) {
    const th = table.tHead.rows[0].cells[i];
    const direction = c.table_sort?.column === column ? c.table_sort.direction : null;
    th.setAttribute("aria-sort", direction === "asc" ? "ascending" : direction === "desc" ? "descending" : "none");
    th.querySelector("button").textContent = column + (direction === "asc" ? " ↑" : direction === "desc" ? " ↓" : " ↕");
    const input = th.querySelector("input");
    const filter = Object.hasOwn(c.table_filters || {}, column) ? c.table_filters[column] : "";
    if (input.value !== filter) input.value = filter;
  }
  const tbody = el("tbody");
  for (const row of resp.rows) {
    const tr = el("tr");
    for (const v of row) tr.appendChild(el("td", {}, v === null ? "" : String(v)));
    tbody.appendChild(tr);
  }
  table.tBodies[0].replaceWith(tbody);
}

// ---------------------------------------------------------------------------
// イベント（クリック・Ctrl＋クリック・空白のダブルクリック・ドラッグ）
// ---------------------------------------------------------------------------

// Plotly のイベント処理の途中で同じグラフを描き直すと、Plotly のマウス操作の後片付けが終わらず、
// 以後のクリックを受け付けなくなる。そのため状態の更新（と描き直し）はイベント処理の後に回す。
function later(op) {
  setTimeout(() => apply(op), 0);
}

function bindEvents(id, body) {
  if (body.dataset.bound === "1") return;
  body.dataset.bound = "1";
  body.on("plotly_click", (ev) => {
    const c = state.charts[id];
    if (!["bar", "pareto"].includes(c.type) || !view[id]) return;
    const p = ev.points.find((pt) => pt.data.type === "bar");
    if (!p) return; // パレート図の累積線のクリックは無視する
    lastBarClick[id] = Date.now();
    const value = view[id][p.x];
    const e = ev.event || {};
    later({ type: "click", chart: id, value, additive: !!(e.ctrlKey || e.metaKey) });
  });
  body.on("plotly_doubleclick", () => {
    if (Date.now() - (lastBarClick[id] || 0) < 400) return; // 棒の上のダブルクリックは解除にしない
    const c = state.charts[id];
    if (!["bar", "pareto"].includes(c.type)) return;
    if (state.marks[id] === undefined) return;
    later({ type: "dblclickBlank", chart: id });
  });
  // 折れ線の範囲選択モードでは、ダブルクリックで plotly_deselect が発火する。
  body.on("plotly_deselect", () => {
    if (state.charts[id].type === "line" && state.marks[id] !== undefined) {
      later({ type: "dblclickBlank", chart: id });
    }
  });
  body.on("plotly_selected", (ev) => {
    const c = state.charts[id];
    if (c.type !== "line" || !ev || !ev.range || !ev.range.x) return;
    const [x0, x1] = ev.range.x;
    if (core.markKind(meta, c) === "range") {
      later({ type: "select", chart: id, range: core.roundRangeToDays(x0, x1) });
    } else if (view[id]) {
      const cats = core.rangeToCategories(view[id], x0, x1);
      if (cats.length) later({ type: "select", chart: id, range: cats }); // どのカテゴリにもかからなければ変えない
    }
  });
}

// ---------------------------------------------------------------------------
// 保存（P2）
// ---------------------------------------------------------------------------

function setupTools() {
  const tools = document.getElementById("page-tools");
  const input = el("input", { type: "text", placeholder: "保存先（.json）", "aria-label": "保存先" });
  const button = el("button", { type: "button" }, "保存");
  const msg = el("span", { class: "page-message", id: "page-message" });
  button.addEventListener("click", async () => {
    const path = input.value.trim();
    if (!path) {
      pageMessage("保存先（.json）を入力してください");
      return;
    }
    const body = { path, overwrite: false, charts: state.charts, marks: state.marks };
    try {
      let resp = await post("/api/save", body);
      if (resp.exists) {
        if (!window.confirm(`${resp.path} は既にあります。上書きしますか？`)) return;
        resp = await post("/api/save", { ...body, overwrite: true });
      }
      pageMessage(resp.saved ? `保存しました: ${resp.path}` : resp.error || "保存できませんでした");
    } catch (e) {
      pageMessage(`保存できませんでした: ${e.message}`);
    }
  });
  tools.append(input, button, msg);
}

// ---------------------------------------------------------------------------
// 起動
// ---------------------------------------------------------------------------

async function init() {
  meta = await (await fetch("/api/meta")).json();
  state = {
    charts: structuredClone(meta.config.charts),
    marks: structuredClone(meta.config.marks || {}),
    clientNotes: {},
  };
  setupTools();
  const resizeObserver = new ResizeObserver((entries) => {
    for (const { target, contentRect } of entries) {
      const plot = target.classList.contains("js-plotly-plot") ? target : target.querySelector(".gantt-plot");
      if (!plot?.layout) continue;
      const chart = state.charts[target.closest(".panel").dataset.chart];
      const legend = chartLegend(chart, contentRect.width);
      if (legend.orientation !== plot.layout.legend.orientation) {
        window.Plotly.relayout(plot, { legend, autosize: true });
      }
    }
  });
  for (const id of Object.keys(state.charts)) {
    renderSettings(id);
    resizeObserver.observe(document.getElementById(`body-${id}`));
  }
  refresh(Object.keys(state.charts));
  window.__explorer = { getState: () => state, apply, meta: () => meta };
}

init().catch((e) => pageMessage(`起動に失敗しました: ${e.message}`));
