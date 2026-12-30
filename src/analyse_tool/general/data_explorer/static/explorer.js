// data_explorer の画面（設定欄・描画・イベント）。状態遷移は explorer_core.js の純粋関数に任せる。
// 仕様: .steering/20261127-data-explorer/design.md「画面（ブラウザ側）」「各グラフの見せ方」。
import * as core from "./explorer_core.js";

const token = document.querySelector('meta[name="explorer-token"]').content;
let meta = null;
let state = null;
const pendingCharts = new Set();
const seq = {}; // グラフごとの要求の連番（古い応答は捨てる）
// 描画部品の表示状態（図の位置 → カテゴリ値の対応 values の解釈にだけ使う）: id → {kind, values}
const chartViews = new Map();
const ganttHistories = new Map();
const flowViews = new Map();
const flowSelections = new Map();
// グラフごとの、最後に棒をクリックした時刻（再描画をまたいで保つ。draw では消さない）
const lastBarClick = new Map();
// 元画面に描くグラフ（meta.config.layout に載っている ID）。ポップアップ専用のグラフは含まない（#79）
let mainIds = new Set();
let resizeObserver = null;
// 開いているポップアップ（#79。.steering/20261208-data-explorer-chart-popup/design.md「ブラウザー」）
let popupState = null;
// ダブルクリックの判定のために保留しているクリック: id → {key, at, timer, run}
const clickGates = new Map();
// 横軸が複数列の棒・パレートの段の目盛り: id → 描き直しに使う値（描画していないグラフは持たない）
const tierViews = new Map();
const CLICK_GATE_MS = 300;

const TYPE_LABELS = { bar: "棒", line: "折れ線", pareto: "パレート図", flow: "前後工程", table: "テーブル", gantt: "ガント", gantt_sel: "直近作業ガント" };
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
const valueKey = core.valueKey;
function labelOf(v) {
  return v === null || v === undefined ? "(NULL)" : String(v);
}
function logGanttTiming(requestId, stage, started) {
  console.info("[data_explorer timing]", {
    request_id: requestId, stage, elapsed_ms: performance.now() - started,
  });
}
async function post(url, body, timing = null) {
  const start = timing ? performance.now() : 0;
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Explorer-Token": token },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  if (!timing) return resp.json();
  const response = await resp.json();
  timing.requestId = resp.headers.get("X-Explorer-Request-Id");
  if (timing.requestId) logGanttTiming(timing.requestId, "gantt.response", start);
  return response;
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
  commit(op, res.state);
}

// 状態を next にして、変わったグラフと下流を描き直す（apply の後半。マークの追加でも使う）
function commit(op, next) {
  const previous = state;
  state = next;
  const history = ganttHistories.get(op.chart);
  if (history && history.signature !== ganttSignature(state.charts[op.chart])) {
    history.selected.clear();
    history.colors.clear();
    history.intervals.clear();
    cancelAnimationFrame(history.frame);
    if (history.panel && history.plot._fullData) refreshGanttHistory(history);
  }
  renderSettings(op.chart);
  const affected = [...new Set([
    ...core.affectedCharts(previous.charts, op.chart), ...core.affectedCharts(state.charts, op.chart),
  ])];
  for (const id of affected) {
    flowViews.delete(id);
    if (flowSelections.delete(id)) highlightFlowSelection(id);
  }
  for (const id of flowSelections.keys()) {
    if (core.flowReceivers(state.charts, id, meta).length) continue;
    flowSelections.delete(id);
    highlightFlowSelection(id);
  }
  if (op.type === "setType" || op.type === "setData") {
    for (const [id, chart] of Object.entries(state.charts)) {
      if (id !== op.chart && (chart.type === "table" || core.isGantt(chart.type))) renderSettings(id);
    }
  }
  refresh(affected);
}

// 描画先があるグラフか（元画面のパネルと、開いているポップアップの複製）
function drawable(id) {
  return !!state.charts[id] && !!document.getElementById(`body-${id}`);
}

function chartRequest(id) {
  const p = popupState;
  if (core.isPopupInstance(id) && p) {
    const period = p.period.current;
    if (core.isGantt(state.charts[id].type)) {
      p.period.fetched.set(id, period ?? state.charts[id].gantt?.range ?? null);
    }
    return core.popupRequest(state, id, { origin: p.origin, match: p.match, range: period ?? undefined });
  }
  const req = core.buildChartRequest(state, id);
  for (const key of Object.keys(req.charts)) if (core.isPopupInstance(key)) delete req.charts[key];
  for (const key of Object.keys(req.marks)) if (core.isPopupInstance(key)) delete req.marks[key];
  return req;
}

function received(id, resp, requestId = null) {
  if (core.isPopupInstance(id)) popupResponse(id, resp);
  return draw(id, resp, requestId);
}

function refresh(ids) {
  window.__explorerPending ??= 0;
  for (const id of ids) {
    if (!drawable(id)) continue;
    if (!pendingCharts.has(id)) {
      pendingCharts.add(id);
      window.__explorerPending += 1;
    }
    seq[id] = (seq[id] || 0) + 1;
    const mine = seq[id];
    const req = chartRequest(id);
    const selected = core.receivedFlowSelections(state.charts, id, flowSelections, meta);
    if (selected.length) {
      req.flow_selections = Object.fromEntries(selected.map(([ref, item]) => [ref, item.selection]));
    }
    const timing = meta.performance_timing && core.isGantt(req.charts[id]?.type) ? {} : null;
    if (req.charts[id]?.type === "gantt_sel") {
      const history = ganttHistories.get(id);
      if (history) history.plot.style.visibility = "hidden";
    }
    post("/api/chart", req, timing)
      .then((resp) => (mine === seq[id] ? received(id, resp, timing?.requestId) : null))
      .catch((e) => (mine === seq[id] ? received(id, { error: `通信に失敗しました: ${e.message}` }) : null))
      .finally(() => {
        if (mine === seq[id]) {
          pendingCharts.delete(id);
          window.__explorerPending -= 1;
        }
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

/** 棒・パレートの「横軸」「横軸2」「横軸3」。ほかの欄で選んだ列は選択肢に出さない。 */
function renderAxisSettings(box, id, c, cols) {
  const axes = core.xColumns(c);
  ["横軸", "横軸2", "横軸3"].forEach((label, index) => {
    const others = axes.filter((_, j) => j !== index);
    const options = cols.filter((n) => !others.includes(n)).map((n) => [n, n]);
    if (index > 0) options.unshift(["", "なし"]);
    box.appendChild(select(label, options, axes[index] || "",
      (v) => apply({ type: "setX", chart: id, index, value: v }), index > axes.length));
  });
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
    if (core.isGantt(c.type)) renderGanttSettings(box, id, c);
    else if (core.MULTI_X_TYPES.has(c.type)) renderAxisSettings(box, id, c, cols);
    else box.appendChild(select("横軸", cols.map((n) => [n, n]), c.x, (v) => apply({ type: "setX", chart: id, value: v })));
    const colorCols = cols.filter((n) => core.colorUsable(meta, c.data, n));
    box.appendChild(
      select("色分け", [["", "なし"], ...colorCols.map((n) => [n, n])], c.color || "", (v) =>
        apply({ type: "setColor", chart: id, value: v || null }),
      ),
    );
  }
  const refOptions = Object.entries(state.charts)
    .filter(([cid, rc]) => cid !== id && mainIds.has(cid) && core.referenceAllowed(c, rc, meta))
    .map(([cid, rc]) => [cid, `${cid} ${rc.title || ""}`.trim()]);
  const refChoices = [["", "なし"], ...refOptions];
  const setRefs = value => apply({ type: "setRef", chart: id, value });
  box.appendChild(c.type === "gantt_sel"
    ? select("参照", refChoices, c.ref?.[0] || "", setRefs)
    : multiSelect("参照", refChoices, c.ref || [], setRefs));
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
  if (c.type !== "table" && !core.isGantt(c.type)) {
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
    const defaultOption = role.startsWith("history_") ? "自動" : role === "mask" ? "なし" : "選択";
    box.appendChild(select(label, [["", defaultOption], ...options.map(([name]) => [name, name])],
      options.some(([name]) => name === gantt[role]) ? gantt[role] : "", value =>
        apply({ type: "setGanttColumn", chart: id, column: role, value })));
  }
  const lanes = [["equipment", "設備別"], ["lot", "ロット別"]];
  const mask = core.ganttMaskAvailable(meta, chart);
  if (mask) lanes.push(["mask", "マスク別"]);
  box.appendChild(select("表示単位", lanes, gantt.lane === "mask" && !mask ? "equipment" : gantt.lane, value =>
    apply({ type: "setGanttLane", chart: id, value })));
  const limit = gantt.lane_limit ?? (chart.type === "gantt" ? core.GANTT_DEFAULT_LANE_LIMIT : "");
  const display = (key, value) => apply({ type: "setGanttDisplay", chart: id, key, value });
  box.appendChild(select("色の割り当て", [["column", "列"], ["selection", "選択ロット"]],
    gantt.color_mode ?? (chart.type === "gantt" ? "column" : "selection"), value => display("color_mode", value)));
  if (chart.type === "gantt") {
    box.appendChild(select("埋め込み履歴", [["yes", "表示する"], ["no", "表示しない"]],
      gantt.embedded_history === false ? "no" : "yes", value => display("embedded_history", value === "yes")));
  }
  const hover = el("label", {}, "ホバー列 ");
  const hoverInput = el("input", { type: "text", placeholder: "自動" });
  hoverInput.value = gantt.hover_columns ? JSON.stringify(gantt.hover_columns) : "";
  hoverInput.addEventListener("change", () => {
    try {
      const value = hoverInput.value.trim() ? JSON.parse(hoverInput.value) : null;
      if (value !== null && (!Array.isArray(value) || !value.every(name => columns.some(([col]) => col === name)))) {
        throw new Error("列名の配列");
      }
      display("hover_columns", value);
    } catch {
      pageMessage("ホバー列は有効な列名の JSON 配列で指定してください");
    }
  });
  hover.append(hoverInput);
  box.append(hover);
  const range = el("label", { class: "gantt-range" }, "固定期間 ");
  const bounds = [0, 1].map((index) => {
    const input = el("input", { type: "datetime-local", step: "any", "aria-label": index ? "固定期間の終了" : "固定期間の開始" });
    input.value = gantt.range?.[index] || "";
    input.addEventListener("change", () => {
      const values = bounds.map(field => field.value);
      if (values.every(value => !value)) display("range", null);
      else if (values.every(Boolean) && ganttTime(values[0]) < ganttTime(values[1])) display("range", values);
      else pageMessage("固定期間の開始と終了を順に指定してください");
    });
    return input;
  });
  const clearRange = el("button", { type: "button" }, "固定期間を解除");
  clearRange.addEventListener("click", () => display("range", null));
  range.append(...bounds, clearRange);
  box.append(range);
  box.appendChild(numberInput("最大レーン数", limit, (value, input) => {
    const next = input.valueAsNumber;
    if (value === "" && chart.type === "gantt_sel") {
      apply({ type: "setGanttLaneLimit", chart: id, value });
    } else if (!input.checkValidity() || !Number.isSafeInteger(next) || next < 1) {
      input.value = String(limit);
    } else if (next !== limit) {
      apply({ type: "setGanttLaneLimit", chart: id, value: next });
    }
  }));
  if (chart.type === "gantt_sel" || gantt.embedded_history !== false) box.appendChild(ganttHistoryInput(id));
}

function ganttHistoryCount(id) {
  return state.charts[id].gantt?.history_count ?? core.GANTT_DEFAULT_HISTORY_COUNT;
}

function ganttHistoryInput(id) {
  const label = el("label", {}, "さかのぼる作業数 ");
  const input = el("input", {
    type: "number", min: "1", step: "1", class: "gantt-history-count",
  });
  input.value = String(ganttHistoryCount(id));
  input.addEventListener("input", () => {
    const next = input.valueAsNumber;
    if (!Number.isSafeInteger(next) || next < 1 || next === ganttHistoryCount(id)) return;
    state = core.applyOp(state, meta, { type: "setGanttHistoryCount", chart: id, value: next }).state;
    for (const peer of input.closest(".panel").querySelectorAll(".gantt-history-count")) {
      if (peer !== input) peer.value = String(next);
    }
    const history = ganttHistories.get(id);
    if (state.charts[id].type === "gantt_sel") refresh([id]);
    else if (history?.panel && history.plot._fullData) refreshGanttHistory(history);
  });
  input.addEventListener("blur", () => { input.value = String(ganttHistoryCount(id)); });
  label.appendChild(input);
  return label;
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
      title: { text: core.escapeLabel(core.xColumns(c).join(" / ")), standoff: 8 },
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
const GANTT_PLOT_CONFIG = { ...PLOT_CONFIG, responsive: false };

function setNotes(id, resp) {
  const box = document.getElementById(`notes-${id}`);
  box.replaceChildren();
  for (const n of state.clientNotes[id] || []) box.appendChild(el("div", {}, n));
  for (const n of resp.notes || []) box.appendChild(el("div", {}, n));
  if (meta.config.popups?.[id] && mainIds.has(id) && !originTypeAllowed(state.charts[id].type)) {
    box.appendChild(el("div", { class: "error" }, "popups の起点として使えなくなりました（このままでは保存できません）"));
  }
  if (resp.error) box.appendChild(el("div", { class: "error" }, resp.error));
  const mark = document.getElementById(`mark-${id}`);
  mark.textContent = core.markingLabel(state.marks[id]);
  for (const [ref, item] of core.receivedFlowSelections(state.charts, id, flowSelections, meta)) {
    const clear = el("button", { type: "button", class: "flow-selection-clear" }, "選択解除");
    clear.addEventListener("click", () => setFlowSelection(ref, null));
    mark.append(el("span", { class: "table-flow-selection" }, item.label), clear);
  }
}

// Plotly のグラフを外す（purge でイベントの登録も外れるので、次に描くときに登録し直す）
function resetPlot(body) {
  if (window.Plotly) {
    for (const gantt of body.querySelectorAll(".gantt-plot")) window.Plotly.purge(gantt);
    window.Plotly.purge(body);
  }
  body.classList.remove("js-plotly-plot");
  body.dataset.bound = "";
  tierViews.delete(body.id);
}

function showText(body, cls, text) {
  resetPlot(body);
  body.replaceChildren(el("div", { class: cls }, text));
}

// resp.kind から図を作る部品を引く表（棒・パレート／折れ線／前後工程）。
const FIGURE_PARTS = {
  category: (id, c, resp) => categoryFigure(id, c, resp, state.marks[id]),
  line: (id, c, resp) => lineFigure(id, c, resp, state.marks[id], core.markKind(meta, c) === "range"),
  flow: (id, c, resp) => flowFigure(id, c, resp),
};

// resp.kind から DOM で描く部品を引く表（明細表）。FIGURE_PARTS の Plotly 部品と並べる。
// DOM のイベントなので発信は `later` を使わず直接 `apply` に渡す。
const DOM_PARTS = {
  table: (id, body, c, resp) => drawTable(
    body, c, resp,
    core.receivedFlowSelections(state.charts, id, flowSelections, meta).length > 0,
    (op) => apply({ ...op, chart: id }),
  ),
};

function draw(id, resp, requestId = null) {
  const body = document.getElementById(`body-${id}`);
  const c = state.charts[id];
  if (!c || !body) return; // 閉じたポップアップの複製に遅れて届いた応答
  // className を丸ごと書き換えると Plotly の js-plotly-plot も消えるので、種類のクラスだけを付け外しする
  for (const t of Object.keys(TYPE_LABELS)) body.classList.toggle(`chart-${t}`, t === c.type);
  if (resp.ignored_flow_selections?.length) {
    const linked = new Set();
    for (const ref of resp.ignored_flow_selections) {
      if (!flowSelections.delete(ref)) continue;
      highlightFlowSelection(ref);
      for (const table of core.flowReceivers(state.charts, ref, meta)) {
        if (table !== id) linked.add(table);
      }
    }
    if (linked.size) refresh([...linked]);
  }
  setNotes(id, resp);
  chartViews.delete(id);
  flowViews.delete(id);
  if (resp.kind !== "gantt" || resp.empty) disposeGanttHistory(id);
  if (resp.kind === "gantt" && c.type === "gantt_sel") {
    state = core.updateGanttMark(state, id, "input", resp.input);
  }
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
  if (DOM_PARTS[resp.kind]) {
    DOM_PARTS[resp.kind](id, body, c, resp);
    drawn(id);
    return;
  }
  if (resp.empty && !(resp.kind === "line" && resp.x && resp.x.length)) {
    if (resp.kind === "gantt") publishGanttSelection(id, null);
    const message = c.type !== "gantt_sel" ? "該当データなし"
      : resp.empty_reason === "selection" ? "起点が選択されていません"
      : "表示期間内に対象作業がありません";
    if (resp.kind === "gantt" && resp.range && core.isPopupInstance(id)) {
      // ポップアップのガントは 0 件でも横軸を残す（ズーム・期間バーで期間を戻せるように）。文言は元画面と同じ
      return drawGantt(id, body, c, resp, requestId, popupViewport(id)).then(() => {
        const history = ganttHistories.get(id);
        if (history?.response === resp) history.plot.before(el("div", { class: "chart-message gantt-empty" }, message));
      });
    }
    showText(body, "chart-message", message);
    if (c.type === "gantt_sel") body.prepend(ganttHistoryInput(id));
    drawn(id);
    return;
  }
  if (resp.kind === "gantt") {
    return drawGantt(id, body, c, resp, requestId, popupViewport(id));
  }
  if (!body.classList.contains("js-plotly-plot")) {
    for (const gantt of body.querySelectorAll(".gantt-plot")) window.Plotly.purge(gantt);
    body.replaceChildren();
    body.dataset.bound = "";
  }
  const kind = FIGURE_PARTS[resp.kind] ? resp.kind : "line";
  const fig = FIGURE_PARTS[kind](id, c, resp);
  if (fig.values !== undefined) chartViews.set(id, { kind, values: fig.values });
  const version = seq[id];
  tierViews.delete(body.id);
  window.Plotly.react(body, fig.data, fig.layout, PLOT_CONFIG).then(async () => {
    if (version !== seq[id]) return;
    if (fig.flowView) flowViews.set(id, fig.flowView);
    bindPanelEvents(id, body);
    if (fig.tiers) {
      tierViews.set(body.id, { ...fig.tiers, id, version });
      await layoutTiers(body);
    }
    if (version === seq[id]) drawn(id);
  });
}

function ganttTime(value) {
  const fraction = value.split(".")[1]?.slice(3);
  return Date.parse(value + "Z") + (fraction ? Number("0." + fraction) : 0);
}

function ganttTextMeasure(fontFamily) {
  const measure = document.createElement("canvas").getContext("2d");
  measure.font = "12px " + fontFamily;
  return measure;
}

function ganttFigure(id, chart, resp, historyStyle = null) {
  const groups = resp.lanes.map(() => []);
  for (const interval of resp.intervals) groups[interval.lane].push(interval);
  const layout = baseLayout(id, chart);
  const colors = seriesColorFn(chart, resp);
  const historyColors = historyStyle?.colors;
  const ranked = !!historyStyle && (chart.type === "gantt_sel" || historyStyle.embedded);
  const laneTitle = { equipment: "設備", lot: "ロット", mask: "マスク" }[resp.lane];
  const includeLaneDetail = !historyColors && resp.hover_columns.length > 0 &&
    !resp.hover_columns.includes(chart.gantt[resp.lane]);
  const traces = new Map();
  const makeTrace = (label, color) => ({
      type: "bar", orientation: "h", name: core.escapeLabel(label),
      x: [], base: [], y: [], width: 0.76, ids: [], customdata: [], hovertext: [],
      ...(ranked
        ? { text: [], textposition: "inside", insidetextanchor: "middle", constraintext: "inside" }
        : {}),
      marker: { color },
      ...(resp.hover_columns.length
        ? { hovertemplate: "%{hovertext}<extra></extra>" }
        : { hoverinfo: "skip" }),
  });
  if (!historyColors) {
    for (const series of resp.series.length ? resp.series : [{ value: null, label: "" }]) {
      traces.set(valueKey(series.value), makeTrace(series.label, colors(series.value)));
    }
  }
  let other;
  let row = 0;
  const boundaries = [];
  const measure = ranked && ganttTextMeasure(historyStyle.fontFamily);
  const pixelsPerMs = ranked && resp.range
    ? historyStyle.width / (ganttTime(resp.range[1]) - ganttTime(resp.range[0])) : 0;
  const tickvals = groups.map((intervals, lane) => {
    const ends = [];
    // 切り詰め後に開始時刻が同じ区間も、元の着工順のまま段分けする。
    for (const interval of intervals) {
      const start = ganttTime(interval.start);
      const end = ganttTime(interval.end);
      let slot = ends.findIndex(previousEnd => previousEnd <= start);
      if (slot === -1) slot = ends.length;
      ends[slot] = end;
      const key = historyColors
        ? (historyColors.has(interval.lot_key) ? interval.lot_key : null)
        : valueKey(interval.series);
      if (historyColors && !traces.has(key)) {
        traces.set(key, makeTrace(key === null ? "その他" : interval.lot_label,
          historyColors.get(key) ?? core.OTHER_SERIES_COLOR));
      }
      const trace = traces.get(key) || (other ??= makeTrace("その他", core.OTHER_SERIES_COLOR));
      const lines = resp.hover_columns.flatMap((name, i) =>
        historyColors && !interval.hover[i] ? [] : [`${name}: ${interval.hover[i]}`]);
      if (includeLaneDetail) lines.push(`${laneTitle}: ${resp.lanes[lane].label}`);
      trace.ids.push(interval.row_id);
      if (ranked) {
        const rank = interval.rank == null ? "" : `−${interval.rank}`;
        const width = (end - start) * pixelsPerMs;
        const label = rank ? `${interval.lot_label} ${rank}` : interval.lot_label;
        let text = "";
        if (width >= 12) {
          if (width >= measure.measureText(label).width + 8) text = label;
          else if (rank && width >= measure.measureText(rank).width + 6) text = rank;
        }
        trace.text.push(core.escapeLabel(text));
      }
      trace.x.push(Math.max(end - start, 0.001));
      // Plotly interprets numeric date bases in the browser's timezone.
      trace.base.push(interval.start);
      trace.y.push(row + slot);
      const fallback = `${resp.lanes[lane].label} ${interval.start}〜${interval.end}`;
      trace.customdata.push(lines.length ? lines.join(" · ") : fallback);
      trace.hovertext.push(lines.map(core.escapeLabel).join("<br>"));
    }
    const center = row + (ends.length - 1) / 2;
    row += ends.length;
    if (lane < groups.length - 1) boundaries.push(row - 0.5);
    return center;
  });
  layout.margin.l = 92;
  layout.height = 104 + Math.max(5, row) * 24;
  layout.barmode = "overlay";
  layout.shapes = boundaries.map(y => ({
    type: "line", xref: "paper", x0: 0, x1: 1, yref: "y", y0: y, y1: y,
    layer: "below", opacity: 0.5, line: { color: cssVar("--text-primary"), width: 1 },
  }));
  layout.showlegend = resp.series.length > 0;
  layout.hovermode = "closest";
  layout.dragmode = historyStyle?.embedded ? false : "zoom";
  Object.assign(layout.xaxis, { type: "date", title: { text: "時刻" } });
  if (resp.range) layout.xaxis.range = resp.range;
  if (historyStyle?.embedded) layout.xaxis.fixedrange = true;
  Object.assign(layout.yaxis, {
    type: "linear", range: [row - 0.5, -0.5], fixedrange: true, tickmode: "array",
    showgrid: false, zeroline: false,
    tickvals, ticktext: resp.lanes.map(lane => core.escapeLabel(lane.label)),
    title: { text: laneTitle },
  });
  const data = [...traces.values()].filter(trace => trace.x.length);
  if (other) data.push(other);
  return { data, layout };
}

function bindGanttPoints(plot, showDetails, history = null) {
  const visible = plot._fullData.filter(trace => trace.visible === true);
  plot.querySelectorAll(".bars.trace").forEach((trace, i) => {
    trace.querySelectorAll(".point path").forEach((point, j) => {
      const value = visible[i]?.customdata[j];
      if (value === undefined) return;
      point.setAttribute("tabindex", "0");
      point.setAttribute("aria-label", value);
      point.onfocus = () => showDetails(value);
      if (!history) return;
      const interval = history.intervals.get(visible[i].ids[j]);
      if (!interval) return;
      point.dataset.ganttRow = interval.row_id;
      if (!interval.lot_key) return;
      point.setAttribute("role", "button");
      point.setAttribute("aria-pressed", String(
        history.selected.get(interval.lot_key)?.row_id === interval.row_id));
      point.onkeydown = event => {
        if (!["Enter", " "].includes(event.key) || event.repeat) return;
        event.preventDefault();
        selectGanttOrigin(history, interval, event.ctrlKey || event.metaKey);
      };
    });
  });
}

function ganttSignature(chart) {
  if (!core.isGantt(chart.type) || !chart.gantt) return null;
  const columns = Object.keys(core.GANTT_ROLES).map(role => chart.gantt[role]);
  return JSON.stringify([chart.type, chart.data, chart.ref, columns]);
}

function createGanttView(id, body, chart) {
  resetPlot(body);
  const plot = el("div", { class: "gantt-plot" });
  const details = el("div", { class: "gantt-details", role: "status" });
  const history = {
    id, body, plot, details, embedded: chart.type === "gantt" && chart.gantt.embedded_history !== false,
    recent: chart.type === "gantt_sel", selected: new Map(), colors: new Map(), intervals: new Map(),
    revision: 0, rendering: Promise.resolve(), drawing: Promise.resolve(),
  };
  details.hidden = true;
  body.replaceChildren(details, plot);
  // 1 回目のクリックで作業名の欄が出て、2 回目が棒から外れることがある（上端のレーン）。保留中ならダブルクリックとして扱う
  body.addEventListener("dblclick", () => {
    if (isOriginChart(id)) gateSecond(id);
  });
  if (history.recent) {
    history.legend = el("div", { class: "gantt-history-legend", "aria-live": "polite" });
    body.prepend(ganttHistoryInput(id), history.legend);
  }
  if (history.embedded) {
    const heading = el("h3", {}, "直近作業のガント");
    const header = el("div", { class: "gantt-history-header" });
    header.append(heading, ganttHistoryInput(id));
    const legend = el("div", { class: "gantt-history-legend", "aria-live": "polite" });
    const status = el("div", { class: "gantt-history-status", role: "status" });
    const lowerDetails = el("div", { class: "gantt-details", role: "status" });
    const lower = el("div", { class: "gantt-plot gantt-history-plot" });
    const panel = el("section", { class: "gantt-history", "aria-label": "直近作業のガント" });
    panel.append(header, legend, status, lowerDetails, lower);
    panel.hidden = lower.hidden = lowerDetails.hidden = true;
    body.after(panel);
    Object.assign(history, { panel, legend, status, lower, lowerDetails });
  }
  ganttHistories.set(id, history);
  return history;
}

function disposeGanttHistory(id) {
  const history = ganttHistories.get(id);
  if (!history) return;
  ganttHistories.delete(id);
  cancelAnimationFrame(history.frame);
  if (history.panel) {
    hideGanttResult(history);
    history.panel.remove();
    history.body.classList.remove("gantt-showing-history");
  }
}

function showGanttDetails(details, value) {
  if (!value) return;
  details.textContent = value;
  details.hidden = false;
}

function ganttVisibleRange(plot) {
  const bounds = plot._fullLayout?.xaxis.range;
  return bounds?.map(value => typeof value === "number"
    ? new Date(value).toISOString().slice(0, -1)
    : value.replace(" ", "T"));
}

const HISTORY_COLORS = ["#bb3448", "#2461ad", "#267352", "#923b98", "#a85c16", "#38747b"];

function assignGanttColors(colors, selected) {
  const keys = new Set(selected.map(item => item.lot_key));
  for (const key of colors.keys()) if (!keys.has(key)) colors.delete(key);
  for (const key of keys) {
    if (colors.has(key)) continue;
    const used = new Set(colors.values());
    let color = HISTORY_COLORS.find(value => !used.has(value));
    for (let index = 0; !color; index++) {
      const candidate = `hsl(${index * 137.508 % 360}, 68%, 38%)`;
      if (!used.has(candidate)) color = candidate;
    }
    colors.set(key, color);
  }
  return colors;
}

function selectGanttOrigin(history, interval, additive) {
  if (!interval?.lot_key || !history.isCurrent() ||
      history.intervals.get(interval.row_id) !== interval) return;
  const key = interval.lot_key;
  if (history.selected.get(key)?.row_id === interval.row_id) {
    history.selected.delete(key);
    history.colors.delete(key);
  } else {
    const currentColor = history.colors.get(key);
    if (!additive) {
      history.selected.clear();
      history.colors.clear();
    }
    history.selected.set(key, interval);
    if (currentColor) history.colors.set(key, currentColor);
    assignGanttColors(history.colors, [...history.selected.values()]);
  }
  updateGanttSelection(history);
}

function publishGanttSelection(id, selection) {
  const next = core.updateGanttMark(state, id, "selection", selection);
  if (next === state) return;
  state = next;
  const receivers = core.selectionReceivers(state.charts, id, meta).filter(drawable);
  for (const receiver of receivers) {
    state = core.updateGanttMark(state, receiver, "input", selection);
  }
  refresh(receivers);
}

function updateGanttSelection(history) {
  const { id, plot, selected } = history;
  const viewport = ganttVisibleRange(plot);
  const origins = [...selected.values()].map(({ row_id, work_key }) => ({ row_id, work_key }));
  publishGanttSelection(id, viewport && origins.length
    ? { data: state.charts[id].data, origins, viewport } : null);
  if (history.embedded) refreshGanttHistory(history);
  else if (plot._fullData) bindGanttPoints(plot, value => showGanttDetails(history.details, value), history);
  if (history.response?.color_mode === "selection" && !history.recent) {
    const key = JSON.stringify(origins);
    if (history.colorKey !== key) {
      history.colorKey = key;
      const range = history.response.range;
      void drawGantt(id, history.body, state.charts[id], history.response, null, viewport || range);
    }
  }
}

function queueGanttSync(history) {
  if (!history.isCurrent()) return;
  const range = ganttVisibleRange(history.plot);
  if (history.requestKey && JSON.stringify(range) !== history.requestRange) {
    history.requestKey = null;
    history.revision += 1;
    if (history.lower) history.lower.style.visibility = "hidden";
  }
  cancelAnimationFrame(history.frame);
  history.frame = requestAnimationFrame(() => {
    if (!history.isCurrent() || !history.selected.size || !history.plot._fullData) return;
    const range = ganttVisibleRange(history.plot);
    if (!range) return;
    const [first, last] = range.map(ganttTime);
    const visible = new Set(history.plot._fullData.filter(trace => trace.visible === true)
      .flatMap(trace => [...trace.ids]));
    for (const [key, selected] of history.selected) {
      const current = history.intervals.get(selected.row_id);
      if (!current || !visible.has(current.row_id) ||
          ganttTime(current.start) >= last || ganttTime(current.end) <= first) {
        history.selected.delete(key);
        history.colors.delete(key);
      }
    }
    updateGanttSelection(history);
  });
}

function ganttLegend(legend, selected, colors) {
  legend.replaceChildren();
  for (const item of selected) {
    const source = selected.some(other => other !== item && other.lot_label === item.lot_label)
      ? `（${item.source_label ?? "出所なし"}）` : "";
    const timestamp = item.actual_start.replace("T", " ");
    addKey(colors.get(item.lot_key), `${item.lot_label}${source} ${timestamp}`);
  }
  addKey(core.OTHER_SERIES_COLOR, "その他");
  function addKey(color, label) {
    const key = el("span", { class: "gantt-history-key" });
    const swatch = el("span", { class: "gantt-history-swatch", "aria-hidden": "true" });
    swatch.style.backgroundColor = color;
    key.append(swatch, document.createTextNode(label));
    legend.appendChild(key);
  }
}

function ganttHistoryAxes({ plot, lower }, labels) {
  const axis = plot._fullLayout.xaxis;
  const left = plot.getBoundingClientRect().left + axis._offset - lower.getBoundingClientRect().left;
  const margin = {
    l: left, r: Math.max(0, lower.clientWidth - left - axis._length),
    t: 28, b: 48, autoexpand: false,
  };
  const measure = ganttTextMeasure(plot._fullLayout.font.family);
  const available = Math.max(12, left - 35);
  const ticktext = labels.map(label => {
    const letters = [...label];
    if (measure.measureText(label).width <= available) return core.escapeLabel(label);
    while (letters.length && measure.measureText(letters.join("") + "…").width > available) {
      letters.pop();
    }
    return core.escapeLabel(letters.join("") + "…");
  });
  return { margin, ticktext, key: JSON.stringify([lower.clientWidth, margin, ticktext]) };
}

function alignGanttPlots(history) {
  const { lower, panel } = history;
  if (!panel || panel.hidden || lower.hidden || lower.style.visibility === "hidden" || !lower._fullLayout) return;
  history.rendering = history.rendering.then(async () => {
    if (panel.hidden || lower.hidden || lower.style.visibility === "hidden") return;
    const { margin, ticktext, key } = ganttHistoryAxes(history, history.lowerLabels);
    if (history.aligned === key) return;
    await window.Plotly.relayout(lower, { autosize: true, margin, "yaxis.ticktext": ticktext });
    history.aligned = key;
  }).catch(error => {
    console.error(error);
  });
}

function hideGanttResult(history) {
  const { lower } = history;
  lower.hidden = history.lowerDetails.hidden = true;
  history.aligned = null;
  history.rendering = history.rendering.then(() => {
    if (!lower.hidden || !lower._fullLayout) return;
    window.Plotly.purge(lower);
    lower.classList.remove("js-plotly-plot");
    lower.dataset.bound = "";
  });
}

async function renderGanttHistory(history, response, current, requestId) {
  const { lower, lowerDetails, id, colors, status } = history;
  if (!current()) return;
  lower.hidden = false;
  const labels = response.lanes.map(lane => lane.label);
  const { margin, ticktext, key } = ganttHistoryAxes(history, labels);
  const figure = ganttFigure(id, state.charts[id], response, {
    colors, embedded: true, width: lower.clientWidth - margin.l - margin.r,
    fontFamily: history.plot._fullLayout.font.family,
  });
  figure.layout.margin = margin;
  figure.layout.xaxis.automargin = false;
  Object.assign(figure.layout.yaxis, { automargin: false, ticktext });
  const alreadyBound = lower.dataset.bound === "1";
  const start = requestId ? performance.now() : 0;
  await window.Plotly.react(lower, figure.data, figure.layout, GANTT_PLOT_CONFIG);
  if (requestId && current()) logGanttTiming(requestId, "gantt.plotly", start);
  if (!alreadyBound) {
    const bind = () => bindGanttPoints(lower, value => showGanttDetails(lowerDetails, value));
    lower.dataset.bound = "1";
    lower.on("plotly_afterplot", bind);
    bind();
  }
  if (!current()) return;
  history.lowerLabels = labels;
  // key は react の前の幅で計算した値。react が幅を測り直さないことがあるので、実幅が合うときだけ記録する
  history.aligned = lower._fullLayout?.width === lower.clientWidth ? key : null;
  lower.style.visibility = "";
  status.textContent = "";
}

function refreshGanttHistory(history) {
  const { id, plot, panel, status, lower } = history;
  const range = ganttVisibleRange(plot);
  const origins = [...history.selected.values()].map(item => item.row_id);
  const active = origins.length > 0 && range;
  panel.hidden = !active;
  history.body.classList.toggle("gantt-showing-history", !!active);
  bindGanttPoints(plot, value => showGanttDetails(history.details, value), history);
  if (!active) {
    history.requestKey = null;
    history.revision += 1;
    hideGanttResult(history);
    return;
  }
  const key = JSON.stringify([origins, range, ganttHistoryCount(id)]);
  if (key === history.requestKey) return;
  history.requestKey = key;
  history.requestRange = JSON.stringify(range);
  const revision = ++history.revision;
  const current = () => ganttHistories.get(id) === history && revision === history.revision;
  const request = { ...core.buildChartRequest(state, id), history: { origins, range } };
  ganttLegend(history.legend, [...history.selected.values()], history.colors);
  status.textContent = "読み込み中…";
  history.lowerDetails.hidden = true;
  lower.style.visibility = "hidden";
  window.__explorerPending += 1;
  const timing = meta.performance_timing ? {} : null;
  post("/api/chart", request, timing).then(async response => {
    if (!current()) return;
    if (response.error) throw new Error(response.error);
    if (response.empty) {
      hideGanttResult(history);
      status.textContent = "表示期間内に対象作業がありません";
      return;
    }
    const render = history.rendering.then(() =>
      renderGanttHistory(history, response, current, timing?.requestId));
    // Keep the queue usable after failure. Await the original promise to display the error.
    history.rendering = render.catch(() => {});
    await render;
    if (!current()) return;
    alignGanttPlots(history);
    await history.rendering;
  }).catch(error => {
    if (!current()) return;
    history.requestKey = null;
    hideGanttResult(history);
    status.textContent = error.message;
  }).finally(() => { window.__explorerPending -= 1; });
}

function ganttClickedBar(plot, event) {
  const { clientX, clientY } = event || {};
  if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) return null;
  // Plotlyのhoverは遅延するため、連続クリックでは直前の別の棒を指すことがある。
  for (const path of plot.querySelectorAll("[data-gantt-row]")) {
    const { left, right, top, bottom } = path.getBoundingClientRect();
    if (left <= clientX && clientX <= right && top <= clientY && clientY <= bottom) return path;
  }
  return null;
}

function drawGantt(id, body, chart, resp, requestId, viewport) {
  let history = ganttHistories.get(id);
  const embedded = chart.type === "gantt" && chart.gantt.embedded_history !== false;
  if (history && (history.embedded !== embedded || history.recent !== (chart.type === "gantt_sel"))) {
    disposeGanttHistory(id);
    history = null;
  }
  const gantt = history ?? createGanttView(id, body, chart);
  const version = seq[id];
  const current = () => ganttHistories.get(id) === gantt && version === seq[id];
  const draw = gantt.drawing.then(() => current() && renderGantt(gantt, chart, resp, requestId, current, viewport));
  gantt.drawing = draw.catch(error => {
    if (!current()) return;
    disposeGanttHistory(id);
    showText(body, "chart-error", `描画に失敗しました: ${error.message}`);
    drawn(id);
  });
  return gantt.drawing;
}

async function renderGantt(history, chart, resp, requestId, current, viewport) {
  const { id, plot, details } = history;
  history.isCurrent = current;
  history.signature = ganttSignature(chart);
  const sameInitialRange = JSON.stringify(history.initialRange) === JSON.stringify(resp.range);
  history.response = resp;
  history.body.querySelector(":scope > .gantt-empty")?.remove();
  history.intervals = new Map(resp.intervals.map(interval => [interval.row_id, interval]));
  history.initialRange = resp.range;
  details.hidden = true;
  details.textContent = "";
  const showDetails = value => showGanttDetails(details, value);
  const saved = state.marks[id]?.selection;
  const initial = plot.dataset.bound !== "1";
  if (saved?.data === chart.data) {
    history.selected.clear();
    for (const { row_id, work_key } of saved.origins) {
      const interval = history.intervals.get(row_id);
      if (interval?.lot_key && interval.work_key === work_key) history.selected.set(interval.lot_key, interval);
    }
  } else {
    history.selected.clear();
  }
  const inputOrigins = resp.origins ?? [];
  const selected = [...history.selected.values()];
  if (resp.color_mode === "selection" || history.embedded) {
    assignGanttColors(history.colors, selected);
  }
  const colors = history.recent ? assignGanttColors(history.inputColors ??= new Map(), inputOrigins) : history.colors;
  if (history.recent) {
    if (resp.color_mode === "selection") ganttLegend(history.legend, inputOrigins, colors);
    else history.legend.replaceChildren();
  }
  const style = history.recent || resp.color_mode === "selection" ? {
    colors: resp.color_mode === "selection" ? colors : null,
    width: Math.max(0, plot.clientWidth - 104),
    fontFamily: getComputedStyle(plot).fontFamily,
  } : null;
  const figure = ganttFigure(id, chart, resp, style);
  const restoredRange = viewport ||
    (history.selected.size && (initial || sameInitialRange) && saved.viewport);
  if (restoredRange) figure.layout.xaxis.range = restoredRange;
  if (resp.color_mode === "selection" && !history.recent) {
    history.colorKey = JSON.stringify(selected.map(({row_id, work_key}) => ({row_id, work_key})));
  }
  const start = requestId ? performance.now() : 0;
  await window.Plotly.react(plot, figure.data, figure.layout, { ...GANTT_PLOT_CONFIG, doubleClick: false });
  if (!current()) return;
  plot.style.visibility = "";
  if (requestId) logGanttTiming(requestId, "gantt.plotly", start);
  if (plot.dataset.bound !== "1") {
    plot.dataset.bound = "1";
    plot.on("plotly_click", ev => {
      // ダブルクリックの 2 回目：1 回目で作業名の欄が出て棒の位置がずれることがあるので、位置では判定しない
      if ((ev.event?.detail ?? 0) >= 2 && isOriginChart(id) && gateSecond(id)) return;
      const point = ev.points[0];
      if (!point) return;
      const event = ev.event?.changedTouches?.[0] ?? ev.event;
      const bar = ganttClickedBar(plot, event);
      const hasPosition = Number.isFinite(event?.clientX) && Number.isFinite(event?.clientY);
      if (hasPosition && !bar) return;
      history.barClickedAt = performance.now();
      showDetails(bar?.getAttribute("aria-label") ?? point.customdata);
      const interval = history.intervals.get(bar?.dataset.ganttRow ?? point.data.ids?.[point.pointNumber]);
      const additive = !!(ev.event?.ctrlKey || ev.event?.metaKey);
      const select = () => selectGanttOrigin(history, interval, additive);
      if (interval && isOriginChart(id)) {
        gateClick(id, interval.row_id, select, () => setTimeout(() => openFromGantt(history, interval), 0));
        return;
      }
      setTimeout(select, 0);
    });
    plot.on("plotly_doubleclick", () => {
      // Plotlyは別の棒への連続クリックもダブルクリックとして扱う。
      if (history.barClickedAt !== undefined && performance.now() - history.barClickedAt < 300) return;
      setTimeout(() => {
        if (ganttHistories.get(id) !== history) return;
        if (core.isPopupInstance(id) && popupState?.period.initial) {
          setPeriod(popupState.period.initial);
          return;
        }
        window.Plotly.relayout(plot, history.initialRange
          ? { "xaxis.range": history.initialRange }
          : { "xaxis.autorange": true });
      }, 0);
    });
    plot.on("plotly_afterplot", () => {
      bindGanttPoints(plot, showDetails, history);
      queueGanttSync(history);
      alignGanttPlots(history);
    });
    plot.on("plotly_relayout", (ev) => {
      if (core.isPopupInstance(id)) popupGanttMoved(history, ev);
      queueGanttSync(history);
    });
    plot.on("plotly_restyle", () => queueGanttSync(history));
  }
  bindGanttPoints(plot, showDetails, history);
  if (history.selected.size) queueGanttSync(history);
  else updateGanttSelection(history);
  alignGanttPlots(history);
  drawn(id);
}

/**
 * 横軸の段の目盛りを、今の軸の幅と表示範囲で作り直す。幅が描いてみないと決まらないので relayout する。
 * これで幅が変わったらもう1回だけ計算する。
 */
async function layoutTiers(body) {
  const view = tierViews.get(body.id);
  if (!view) return;
  const measure = document.createElement("canvas").getContext("2d");
  let used = null;
  for (let pass = 0; pass < 2; pass++) {
    if (view !== tierViews.get(body.id) || view.version !== seq[view.id] || !body._fullLayout) return;
    const full = body._fullLayout;
    const length = full.xaxis._length;
    if (length === used) break;
    used = length;
    measure.font = `12px ${full.font.family}`;
    const xs = view.cats.map((_, i) => i);
    const tiers = core.xTierLayout(view.cats, {
      grouped: view.grouped, length, range: [...full.xaxis.range], angle: view.angle,
      measure: (text) => measure.measureText(text).width,
    });
    await window.Plotly.relayout(body, {
      "xaxis.tickvals": xs,
      "xaxis.ticktext": xs.map((i) => core.escapeLabel(tiers.ticks.get(i) ?? "")),
      "xaxis.title.standoff": tiers.standoff,
      annotations: [...view.annotations, ...tiers.tiers.map((t) => ({
        name: `x-tier-${t.level}`, text: core.escapeLabel(t.text), xref: "paper", x: t.x / length,
        xanchor: "center", yref: "paper", y: 0, yanchor: "top", yshift: -t.y, showarrow: false,
        borderpad: 0, font: { size: 12 },
      }))],
      shapes: [...view.shapes, ...tiers.lines.map((l) => ({
        name: "x-tier-line", type: "line", xref: "paper", x0: l.x / length, x1: l.x / length,
        yref: "paper", yanchor: 0, ysizemode: "pixel", y0: -l.top, y1: -l.bottom,
        line: { color: cssVar("--text-secondary"), width: 1 },
      }))],
    });
  }
}

function seriesColorFn(c, resp) {
  const single = resp.series.length === 1 && resp.series[0].value === null;
  if (!c.color || single) {
    return () => palette()[0];
  }
  const map = core.seriesColors(meta, c.data, c.color, palette());
  return (v) => map.get(v);
}

// 自分の marks（{values:[…]} など）から、強調するカテゴリの集合を作る。
function markedKeys(mark) {
  return mark && mark.values ? new Set(mark.values.map(valueKey)) : null;
}

function categoryTraces(c, resp, cats, xs, { mark = null, useMarks = true, hoverLabels = null } = {}) {
  const colorOf = seriesColorFn(c, resp);
  const marked = useMarks ? markedKeys(mark) : null;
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
function differenceParetoTraces(resp, mark) {
  const indices = resp.diff_order.map(value => resp.series.findIndex(s => s.value === value));
  const names = indices.map(i => core.escapeLabel(resp.series[i].label));
  const signs = [
    { sign: 1, name: names[0] + "が多い", color: isDark() ? "#ff8580" : "#bf3935" },
    { sign: -1, name: names[1] + "が多い", color: isDark() ? "#79b5ff" : "#265eac" },
    { sign: 0, name: "同数", color: core.OTHER_SERIES_COLOR },
  ];
  const marked = markedKeys(mark);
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

// 棒・パレートの図。自分の body・設定・応答・marks だけから {data, layout, values} を作る。
function categoryFigure(id, c, resp, mark) {
  const cats = resp.categories;
  const xs = cats.map((_, i) => i);
  const values = cats.map((cat) => cat.value);
  const layout = baseLayout(id, c);
  layout.barmode = c.bar_mode || "group";
  layout.bargap = 0.2;
  tickAxis(layout, xs, cats.map((cat) => cat.label));
  const multi = cats[0]?.labels !== undefined;
  // 横軸が複数列のときの目盛りは、描いた後の実際の幅で作る（layoutTiers）
  if (multi) layout.xaxis.ticktext = xs.map(() => "");
  const diffPareto = c.type === "pareto" && c.diff && c.bar_mode !== "stack" && resp.diff_order?.length === 2;
  const data = diffPareto ? differenceParetoTraces(resp, mark) : categoryTraces(c, resp, cats, xs, { mark });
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
  const tiers = multi ? {
    cats: cats.map((cat) => ({ labels: cat.labels, keys: cat.value.map(core.valueKey) })),
    grouped: c.type === "bar", angle: c.x_tick_angle ?? 0,
    shapes: layout.shapes || [], annotations: layout.annotations || [],
  } : undefined;
  return { data, layout, values, tiers };
}

function flowLabel(cat) {
  const off = cat.offset;
  const sign = off > 0 ? "+" : off < 0 ? "−" : "";
  return `${sign}${Math.abs(off)} ${cat.label}`;
}

function flowFigure(id, c, resp) {
  const cats = resp.categories;
  const xs = cats.map((_, i) => i);
  const layout = baseLayout(id, c);
  layout.barmode = "group";
  const texts = cats.map(flowLabel);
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
  const data = categoryTraces(c, resp, cats, xs, { useMarks: false, hoverLabels: texts });
  const flowView = c.agg === "count" ? { cats, series: resp.series, traceCount: data.length } : null;
  return { data, layout, flowView };
}

function sameFlowPoint(selection, cat, series) {
  return selection?.series === series && selection.offset === cat.offset && selection.value === cat.value;
}

function highlightFlowSelection(id) {
  const body = document.getElementById(`body-${id}`);
  if (!body?.data?.length) return;
  const selection = flowSelections.get(id)?.selection;
  if (!selection) {
    window.Plotly.restyle(body, { "marker.opacity": 1, "marker.line.color": "transparent" });
    return;
  }
  const plotted = flowViews.get(id);
  if (!plotted) return;
  const traces = Array.from({ length: plotted.traceCount }, (_, i) => i);
  const active = cssVar("--text-primary");
  window.Plotly.restyle(body, {
    "marker.opacity": traces.map(i => plotted.cats.map(cat =>
      sameFlowPoint(selection, cat, i) ? 1 : 0.5)),
    "marker.line.color": traces.map(i => plotted.cats.map(cat =>
      sameFlowPoint(selection, cat, i) ? active : "transparent")),
  }, traces);
}

function setFlowSelection(id, item) {
  if (item) flowSelections.set(id, item);
  else flowSelections.delete(id);
  highlightFlowSelection(id);
  refresh(core.flowReceivers(state.charts, id, meta));
}

// 折れ線の図。`rangeKind` が真なら日時の横軸（範囲選択）。{data, layout, values} を返す（日時軸の values は null）。
function lineFigure(id, c, resp, mark, rangeKind) {
  const layout = baseLayout(id, c);
  layout.dragmode = "select";
  layout.selectdirection = "h";
  layout.hovermode = "x unified";
  const colorOf = seriesColorFn(c, resp);
  const datetime = rangeKind;
  let values = null;
  let xs = resp.x;
  if (datetime) {
    layout.xaxis.type = "date";
    layout.xaxis.tickformat = "%Y-%m-%d";
    layout.xaxis.dtick = 86400000 * Math.max(1, Math.ceil(resp.x.length / 15));
  } else {
    values = resp.x;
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
  const m = mark;
  if (datetime && m && m.start) {
    layout.shapes = [
      {
        type: "rect", xref: "x", yref: "paper", layer: "below", line: { width: 0 },
        x0: `${m.start} 00:00`, x1: `${m.end} 23:59`, y0: 0, y1: 1, fillcolor: cssVar("--band"),
      },
    ];
  }
  return { data, layout, values };
}

function drawTable(body, c, resp, flowFiltered, emit) {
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
      button.addEventListener("click", () => emit({ type: "cycleTableSort", column }));
      const input = el("input", { type: "search", placeholder: "絞り込み", "aria-label": column + "で絞り込み" });
      input.addEventListener("input", () => emit({ type: "setTableFilter", column, value: input.value }));
      th.append(button, input);
      head.appendChild(th);
    }
    table.createTBody();
    body.replaceChildren(total, table);
  }
  const filtered = Object.keys(c.table_filters || {}).length > 0 || flowFiltered;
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

// 棒・パレートのイベント。`getView`・`getMark` はイベントが起きた時点の表示状態・marks を返す。
// 返り値はイベント名 → ハンドラー。`emit(op)` はグラフ ID を閉じ込めた発信（`later` 経由）。
// `originClick(value, additive)` は起点として使えるグラフのクリックを保留したら true を返す（ダブルクリックで開く）。
function bindCategoryEvents(id, getView, getMark, emit, originClick) {
  return {
    plotly_click: (ev) => {
      const v = getView();
      if (v?.kind !== "category" || !v.values) return;
      const p = ev.points.find((pt) => pt.data.type === "bar");
      if (!p) return; // パレート図の累積線のクリックは無視する
      lastBarClick.set(id, Date.now());
      const e = ev.event || {};
      const value = v.values[p.x];
      const additive = !!(e.ctrlKey || e.metaKey);
      if (value !== undefined && originClick(value, additive)) return;
      emit({ type: "click", value, additive });
    },
    plotly_doubleclick: () => {
      if (Date.now() - (lastBarClick.get(id) || 0) < 400) return; // 棒の上のダブルクリックは解除にしない
      if (getMark() === undefined) return;
      emit({ type: "dblclickBlank" });
    },
  };
}

// 折れ線のイベント。`getRangeKind` はイベント時点の判定（描画時の値は使わない）。
function bindLineEvents(getView, getMark, getRangeKind, emit) {
  return {
    // 範囲選択モードでは、ダブルクリックで plotly_deselect が発火する。
    plotly_deselect: () => {
      if (getMark() !== undefined) emit({ type: "dblclickBlank" });
    },
    plotly_selected: (ev) => {
      if (!ev || !ev.range || !ev.range.x) return;
      const [x0, x1] = ev.range.x;
      if (getRangeKind()) {
        emit({ type: "select", range: core.roundRangeToDays(x0, x1) });
        return;
      }
      const v = getView();
      if (v?.kind !== "line" || !v.values) return;
      const cats = core.rangeToCategories(v.values, x0, x1);
      if (cats.length) emit({ type: "select", range: cats }); // どのカテゴリにもかからなければ変えない
    },
  };
}

// 前後工程のイベント。`getView`・`getSelection`・`hasReceivers` はイベント時点の表示・選択・受け手の有無、
// `select(item)` は ID を閉じ込めた発信（item が null なら解除）。
// 棒を押した時点の表示のまま受け手が残っているときだけ、同じ棒なら解除、違う棒なら置き換える（1件だけ）。
function bindFlowEvents(getView, getSelection, hasReceivers, select) {
  return {
    plotly_click: (ev) => {
      const point = ev.points.find((pt) => pt.data.type === "bar");
      const plotted = getView();
      const series = point?.curveNumber;
      const cat = plotted?.cats[point?.x];
      if (!cat || !plotted.series[series] || !(cat.values[series] > 0) || !hasReceivers()) return;
      setTimeout(() => {
        if (getView() !== plotted || !hasReceivers()) return;
        const entry = plotted.series[series];
        select(sameFlowPoint(getSelection(), cat, series) ? null : {
          selection: { offset: cat.offset, value: cat.value, series, series_value: entry.value },
          label: `${flowLabel(cat)} · ${entry.label}`,
        });
      }, 0);
    },
  };
}

// 結線は Plotly の要素ごとに1回だけ。種別を変えても同じ body が再利用されるため、
// 発信するかどうかはイベント時点の種別で、各部品のハンドラーに振り分ける。
function bindPanelEvents(id, body) {
  if (body.dataset.bound === "1") return;
  body.dataset.bound = "1";
  const getView = () => chartViews.get(id);
  const getMark = () => state.marks[id];
  const getRangeKind = () => core.markKind(meta, state.charts[id]) === "range";
  const emit = (op) => later({ ...op, chart: id });
  const originClick = (value, additive) => {
    if (!isOriginChart(id)) return false;
    gateClick(id, valueKey(value), () => apply({ type: "click", chart: id, value, additive }),
      () => setTimeout(() => openFromBar(id, value), 0));
    return true;
  };
  const parts = {
    category: bindCategoryEvents(id, getView, getMark, emit, originClick),
    line: bindLineEvents(getView, getMark, getRangeKind, emit),
    flow: bindFlowEvents(
      () => flowViews.get(id),
      () => flowSelections.get(id)?.selection,
      () => core.flowReceivers(state.charts, id, meta).length > 0,
      (item) => setFlowSelection(id, item),
    ),
  };
  const partOf = (eventName) => {
    const type = state.charts[id].type;
    const part = type === "flow" ? parts.flow : type === "line" ? parts.line : ["bar", "pareto"].includes(type) ? parts.category : null;
    return part?.[eventName] ?? null;
  };
  // 横軸を拡大・元に戻したら段を作り直す（イベント処理の後に回す。later と同じ理由）
  body.on("plotly_relayout", (ev) => {
    if (tierViews.has(body.id) && Object.keys(ev || {}).some((k) => /^xaxis\.(range|autorange)/.test(k))) {
      setTimeout(() => layoutTiers(body), 0);
    }
  });
  for (const eventName of ["plotly_click", "plotly_doubleclick", "plotly_deselect", "plotly_selected"]) {
    body.on(eventName, (ev) => partOf(eventName)?.(ev));
  }
}


// ---------------------------------------------------------------------------
// ポップアップ（#79。.steering/20261208-data-explorer-chart-popup/design.md「ブラウザー」）
// ---------------------------------------------------------------------------

function originTypeAllowed(type) {
  return (meta.popup_origin_types || []).includes(type);
}

/** 起点として使えるグラフ（popups に設定があり、元画面に描かれ、いまの種類が起点にできる種類）。 */
function isOriginChart(id) {
  return !!meta.config.popups?.[id] && mainIds.has(id) && !popupState && originTypeAllowed(state.charts[id]?.type);
}

/** 起点のクリックを 300ms 保留し、同じ項目への 2 回目ならダブルクリック（保留したクリックは捨てる）。 */
function gateClick(id, key, run, onDouble) {
  const pending = clickGates.get(id);
  if (pending) {
    clearTimeout(pending.timer);
    clickGates.delete(id);
    if (pending.key === key && performance.now() - pending.at <= CLICK_GATE_MS) {
      pending.onDouble();
      return;
    }
    pending.run();
  }
  const entry = { key, at: performance.now(), run, onDouble };
  entry.timer = setTimeout(() => {
    if (clickGates.get(id) !== entry) return;
    clickGates.delete(id);
    run();
  }, CLICK_GATE_MS);
  clickGates.set(id, entry);
}

/** 保留中のクリックがあれば、その項目のダブルクリックとして扱う（扱ったら true）。 */
function gateSecond(id) {
  const pending = clickGates.get(id);
  if (!pending || performance.now() - pending.at > CLICK_GATE_MS) return false;
  clearTimeout(pending.timer);
  clickGates.delete(id);
  pending.onDouble();
  return true;
}

function cancelClickGates() {
  for (const entry of clickGates.values()) clearTimeout(entry.timer);
  clickGates.clear();
}

/** 棒・パレートの起点：マークに足して（解除しない）開く。 */
function openFromBar(id, value) {
  if (!isOriginChart(id)) return;
  const next = core.addMark(state, id, value);
  if (next !== state) commit({ type: "click", chart: id }, next);
  openPopup(id);
}

/** ガントの起点に作業を足す（同じ行なら何もしない。同じロットの起点は置き換える＝既存の規則）。 */
function addGanttOrigin(history, interval) {
  if (!interval?.lot_key || !history.isCurrent() || history.intervals.get(interval.row_id) !== interval) return;
  const key = interval.lot_key;
  if (history.selected.get(key)?.row_id === interval.row_id) return;
  history.selected.set(key, interval);
  assignGanttColors(history.colors, [...history.selected.values()]);
  updateGanttSelection(history);
}

function openFromGantt(history, interval) {
  const { id } = history;
  if (!isOriginChart(id) || !history.isCurrent()) return;
  addGanttOrigin(history, interval);
  if (!state.marks[id]?.selection?.origins?.length) {
    showGanttDetails(history.details, "起点に選べない作業です");
    return;
  }
  openPopup(id, ganttVisibleRange(history.plot));
}

/** 元画面と同じ構造・ID 規則のパネル（設定欄なし。タイトル行は接頭辞を外した元の ID）。 */
function popupPanel(instanceId, chart) {
  const panel = el("section", { class: "panel", id: `panel-${instanceId}`, "data-chart": instanceId });
  const title = el("div", { class: "panel-title" });
  title.append(
    el("b", {}, instanceId.slice(core.POPUP_PREFIX.length)), " ",
    el("span", { class: "title" }, chart.title || ""),
    el("span", { class: "mark-info", id: `mark-${instanceId}` }),
  );
  const body = el("div", { class: `chart-body chart-${chart.type}`, id: `body-${instanceId}` });
  body.appendChild(el("div", { class: "chart-message" }, "読み込み中…"));
  panel.append(title, el("div", { class: "notes", id: `notes-${instanceId}` }), body);
  return panel;
}

function periodText(range) {
  return String(range).replace(" ", "T").slice(0, 19);
}
function periodMs(value) {
  return Date.parse(String(value).replace(" ", "T") + "Z");
}
function sameRange(a, b) {
  return !!a && !!b && a.every((v, i) => Math.abs(periodMs(v) - periodMs(b[i])) < 1);
}
function containsRange(outer, inner) {
  return periodMs(outer[0]) <= periodMs(inner[0]) && periodMs(inner[1]) <= periodMs(outer[1]);
}

function periodBar(p) {
  const bar = el("div", { class: "popup-period" });
  const input = label => el("input", { type: "datetime-local", step: "1", "aria-label": label });
  const start = input("期間の開始");
  const end = input("期間の終了");
  const button = (text, next) => {
    const b = el("button", { type: "button" }, text);
    b.addEventListener("click", () => {
      if (p.period.current) setPeriod(next());
    });
    return b;
  };
  const message = el("span", { class: "msg", role: "status" });
  const read = () => {
    const [a, b] = [start.value, end.value];
    if (!a || !b || !(periodMs(a) < periodMs(b))) {
      message.textContent = "開始と終了を順に指定してください";
      return;
    }
    message.textContent = "";
    setPeriod([periodText(a), periodText(b)]);
  };
  start.addEventListener("change", read);
  end.addEventListener("change", read);
  const buttons = [
    button("広げる", () => core.widenPeriod(p.period.current)),
    button("狭める", () => core.narrowPeriod(p.period.current)),
    button("元の範囲", () => p.period.initial),
  ];
  bar.append("期間 ", start, " 〜 ", end, ...buttons, message);
  p.periodNodes = { start, end, buttons, message };
  return bar;
}

function updatePeriodBar(p) {
  const nodes = p.periodNodes;
  if (!nodes) return;
  const current = p.period.current;
  nodes.start.value = current ? periodText(current[0]) : "";
  nodes.end.value = current ? periodText(current[1]) : "";
  for (const b of nodes.buttons) b.disabled = !current;
  if (current) nodes.message.textContent = "";
}

function setHeading(p, condition) {
  p.heading.textContent = core.popupHeading(state.charts[p.origin], p.origin, condition);
}

function openPopup(origin, range = null) {
  if (popupState) closePopup();
  const def = meta.config.popups[origin];
  state = { ...state, charts: core.popupCharts(state.charts, def.layout) };
  const ids = [...new Set(def.layout.flat())].map(id => core.POPUP_PREFIX + id);
  const gantts = ids.filter(id => core.isGantt(state.charts[id].type));
  const originChart = state.charts[origin];
  const ganttOrigin = core.isGantt(originChart.type);
  const p = {
    origin, match: def.match, ids, gantts, ganttOrigin, headed: false, frame: 0,
    focus: document.activeElement, inerted: [],
    period: {
      initial: null, current: null, fetched: new Map(), ranges: new Map(),
      waiting: new Set(ganttOrigin ? [] : gantts), omitted: new Set(),
    },
  };
  if (ganttOrigin && range) p.period.initial = p.period.current = range;

  const overlay = el("div", { class: "popup-overlay" });
  const box = el("div", { class: "popup", role: "dialog", "aria-modal": "true" });
  const top = el("div", { class: "popup-top" });
  const header = el("div", { class: "popup-header" });
  p.heading = el("span", { class: "popup-heading" });
  const closeButton = el("button", { type: "button", class: "popup-close" }, "閉じる（Esc）");
  closeButton.addEventListener("click", () => closePopup());
  header.append(p.heading, closeButton);
  top.append(header);
  if (gantts.length) top.append(periodBar(p));
  const content = el("div", { class: "popup-body" });
  for (const row of def.layout) {
    const line = el("div", { class: "row" });
    line.style.setProperty("--cols", String(row.length));
    for (const id of row) line.appendChild(popupPanel(core.POPUP_PREFIX + id, state.charts[core.POPUP_PREFIX + id]));
    content.appendChild(line);
  }
  box.append(top, content);
  overlay.appendChild(box);
  // 背景のクリックは、押したのも離したのも背景のときだけ閉じる（中で押して外で離しても閉じない）
  let pressedOutside = false;
  overlay.addEventListener("pointerdown", event => { pressedOutside = event.target === overlay; });
  overlay.addEventListener("click", event => {
    if (event.target === overlay && pressedOutside) closePopup();
    pressedOutside = false;
  });
  for (const child of document.body.children) {
    if (child.tagName === "SCRIPT" || child.inert) continue;
    child.inert = true;
    p.inerted.push(child);
  }
  p.overlay = overlay;
  document.documentElement.classList.add("popup-open");
  document.body.appendChild(overlay);
  popupState = p;
  if (ganttOrigin) setHeading(p, { pending: state.marks[origin]?.selection?.origins?.length ?? 0 });
  else {
    const values = (state.marks[origin]?.values ?? []).map(v => (Array.isArray(v) ? v : [v]));
    setHeading(p, { columns: core.xColumns(originChart), values });
  }
  updatePeriodBar(p);
  closeButton.focus({ preventScroll: true });
  for (const id of ids) resizeObserver?.observe(document.getElementById(`body-${id}`));
  refresh(ids);
}

function closePopup() {
  const p = popupState;
  if (!p) return;
  popupState = null;
  cancelAnimationFrame(p.frame);
  cancelClickGates();
  const charts = { ...state.charts };
  const marks = { ...state.marks };
  for (const id of p.ids) {
    seq[id] = (seq[id] || 0) + 1; // 取得中の応答は連番の不一致で捨てる
    if (pendingCharts.delete(id)) window.__explorerPending -= 1;
    chartViews.delete(id);
    flowViews.delete(id);
    flowSelections.delete(id);
    lastBarClick.delete(id);
    disposeGanttHistory(id);
    const body = document.getElementById(`body-${id}`);
    if (body) {
      resizeObserver?.unobserve(body);
      resetPlot(body);
    }
    delete charts[id];
    delete marks[id];
  }
  state = { ...state, charts, marks };
  p.overlay.remove();
  for (const child of p.inerted) child.inert = false;
  document.documentElement.classList.remove("popup-open");
  p.focus?.focus?.({ preventScroll: true });
}

function popupViewport(id) {
  const current = core.isPopupInstance(id) ? popupState?.period.current : null;
  return current ? [...current] : undefined;
}

function responseRange(resp) {
  if (resp.range) return resp.range;
  const intervals = resp.intervals || [];
  if (!intervals.length) return null;
  const start = intervals.reduce((a, b) => (periodMs(b.start) < periodMs(a.start) ? b : a)).start;
  const end = intervals.reduce((a, b) => (periodMs(b.end) > periodMs(a.end) ? b : a)).end;
  return [start, end];
}

/** 複製の応答を描く前の処理（見出し・初期の表示期間）。 */
function popupResponse(id, resp) {
  const p = popupState;
  if (!p || !p.ids.includes(id)) return;
  if (p.ganttOrigin && resp.popup_origin && !p.headed) {
    p.headed = true;
    setHeading(p, resp.popup_origin);
  }
  if (!p.gantts.includes(id)) return;
  const period = p.period;
  if ((resp.notes || []).some(note => note.includes("省略"))) period.omitted.add(id);
  else period.omitted.delete(id);
  if (!period.waiting.has(id)) return;
  period.waiting.delete(id);
  period.ranges.set(id, resp.error ? null : responseRange(resp));
  if (period.waiting.size) return;
  // 棒・パレート起点：各ガントの最初の応答の範囲の両端を合わせて初期の期間にする
  const initial = core.unionRange([...period.ranges.values()]);
  if (!initial) return;
  period.initial = period.current = initial;
  updatePeriodBar(p);
  syncPopupPlots(p);
  const stale = p.gantts.filter(gid => period.fetched.get(gid) && !containsRange(period.fetched.get(gid), initial));
  if (stale.length) refresh(stale);
}

/** 期間を変える（期間バー・ボタン・マウス・空白のダブルクリック）。 */
function setPeriod(range) {
  const p = popupState;
  if (!p || !range || sameRange(p.period.current, range)) return;
  const period = p.period;
  period.current = [...range];
  updatePeriodBar(p);
  syncPopupPlots(p);
  cancelAnimationFrame(p.frame);
  p.frame = requestAnimationFrame(() => {
    if (popupState !== p) return;
    const ids = p.gantts.filter(id => state.charts[id].type === "gantt_sel" || period.omitted.has(id) ||
      (period.fetched.get(id) && !containsRange(period.fetched.get(id), period.current)));
    if (ids.length) refresh(ids);
  });
}

/** 描画済みのガントの複製の横軸を、現在の期間にそろえる。 */
function syncPopupPlots(p) {
  for (const id of p.gantts) {
    const history = ganttHistories.get(id);
    if (!history) continue;
    history.drawing.then(() => {
      const current = p.period.current;
      if (popupState !== p || ganttHistories.get(id) !== history || !history.plot._fullLayout || !current) return;
      if (!sameRange(ganttVisibleRange(history.plot), current)) {
        window.Plotly.relayout(history.plot, { "xaxis.range": [...current] });
      }
    });
  }
}

/** 複製のガントをマウスで動かしたら、その範囲を共通の期間にする。 */
function popupGanttMoved(history, event) {
  const p = popupState;
  if (!p || !p.period.initial || !p.gantts.includes(history.id)) return;
  if (!Object.keys(event || {}).some(key => key.startsWith("xaxis.range"))) return;
  const range = ganttVisibleRange(history.plot);
  if (range) setPeriod(range);
}

// ---------------------------------------------------------------------------
// データの欄（SQL データ。.steering/20261206-data-explorer-sql-dataset/design.md 8・9 章）
// ---------------------------------------------------------------------------

const dataPanel = { target: null, dirty: false, running: false, timer: null, nodes: null };
const NUMERIC_TYPE = /^(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT|UTINYINT|USMALLINT|UINTEGER|UBIGINT|UHUGEINT|FLOAT|DOUBLE|DECIMAL)/;

function setupDataPanel(toggle) {
  const panel = document.getElementById("data-panel");
  const close = el("button", { type: "button", id: "data-close" }, "閉じる");
  const title = el("div", { class: "data-title" });
  title.append(el("b", {}, "データ"), close);
  const list = el("div", { class: "list-wrap", id: "data-list" });
  const add = el("button", { type: "button", id: "data-add" }, "SQL データを追加");
  const addRow = el("div", { class: "data-actions" });
  addRow.append(add);

  const editor = el("div", { class: "data-editor", id: "data-editor" });
  editor.hidden = true;
  const head = el("div", { class: "data-editor-head", id: "data-editor-head" });
  const nameRow = el("div", { class: "data-name-row", id: "data-name-row" });
  const nameLabel = el("label", {}, "データ名 ");
  const name = el("input", { type: "text", id: "data-name", "aria-label": "データ名" });
  nameLabel.append(name);
  nameRow.append(nameLabel);
  const sql = el("textarea", { rows: "8", id: "data-sql", "aria-label": "SQL", spellcheck: "false" });
  const actions = el("div", { class: "data-actions" });
  const preview = el("button", { type: "button", id: "data-preview" }, "試しに実行");
  const applyButton = el("button", { type: "button", class: "primary", id: "data-apply" }, "適用");
  const running = el("span", { id: "data-running" });
  running.hidden = true;
  const cancel = el("button", { type: "button", class: "stop", id: "data-cancel" }, "中止");
  const elapsed = el("span", { class: "running", id: "data-elapsed" });
  running.append(cancel, " ", elapsed);
  actions.append(preview, applyButton, running);
  const result = el("div", { id: "data-result" });
  const message = el("div", { id: "data-message", role: "status" });
  editor.append(head, nameRow, sql, actions, result, message);
  panel.append(title, list, addRow, editor);
  dataPanel.nodes = { panel, toggle, list, add, editor, head, nameRow, name, sql, preview, applyButton, running, cancel, elapsed, result, message };

  const setOpen = (open) => {
    panel.hidden = !open;
    toggle.setAttribute("aria-pressed", String(open));
  };
  toggle.addEventListener("click", () => setOpen(panel.hidden));
  close.addEventListener("click", () => setOpen(false));
  add.addEventListener("click", () => openDataEditor(null));
  for (const input of [name, sql]) input.addEventListener("input", () => { dataPanel.dirty = true; });
  preview.addEventListener("click", () => runSql("preview"));
  applyButton.addEventListener("click", () => runSql("apply"));
  cancel.addEventListener("click", () => {
    post("/api/sql/cancel", {}).catch((e) => showDataMessage(`中止を送れませんでした: ${e.message}`, "error"));
  });
  renderDataList();
}

function renderDataList() {
  const { list } = dataPanel.nodes;
  const table = el("table");
  const thead = el("thead");
  const hr = el("tr");
  hr.append(el("th", {}, "データ名"), el("th", {}, "種類"), el("th", { class: "num" }, "行数"), el("th", {}, "定義元"), el("th"));
  thead.append(hr);
  const tbody = el("tbody");
  for (const row of core.datasetTableRows(meta)) {
    const tr = el("tr", { "data-name": row.name });
    if (dataPanel.target && !dataPanel.target.new && dataPanel.target.name === row.name) tr.classList.add("editing");
    const kind = el("span", { class: row.kind === "sql" ? "kind sql" : "kind" }, row.kindLabel);
    const kindCell = el("td");
    kindCell.append(kind);
    const editCell = el("td");
    if (row.editable) {
      const edit = el("button", { type: "button", class: "edit", "data-name": row.name }, "編集");
      edit.disabled = dataPanel.running;
      edit.addEventListener("click", () => openDataEditor(row.name));
      editCell.append(edit);
    }
    tr.append(el("td", {}, row.name), kindCell, el("td", { class: "num" }, row.rows), el("td", { class: "muted" }, row.origin), editCell);
    tbody.append(tr);
  }
  table.append(thead, tbody);
  list.replaceChildren(table);
}

function setDataEditorHead() {
  const { head, nameRow } = dataPanel.nodes;
  const target = dataPanel.target;
  if (target.new) {
    head.replaceChildren(el("b", {}, "SQL データを追加"));
  } else {
    head.replaceChildren(
      el("b", {}, `編集: ${target.name}`), " ",
      el("span", { class: "muted" }, `— 「適用」すると ${target.name} と、${target.name} を使うデータ・グラフを作り直します`),
    );
  }
  nameRow.hidden = !target.new;
}

function openDataEditor(name) {
  if (dataPanel.running) return;
  if (dataPanel.dirty && !window.confirm("編集中の SQL を破棄しますか？")) return;
  const { editor, name: nameInput, sql, result, message } = dataPanel.nodes;
  dataPanel.target = name === null ? { name: "", new: true } : { name, new: false };
  setDataEditorHead();
  nameInput.value = "";
  sql.value = name === null ? "" : meta.datasets?.[name]?.sql || "";
  result.replaceChildren();
  message.replaceChildren();
  dataPanel.dirty = false;
  editor.hidden = false;
  renderDataList();
  (name === null ? nameInput : sql).focus();
}

function showDataMessage(text, kind, withCancel = false) {
  const { message } = dataPanel.nodes;
  const box = el("div", { class: kind === "done" ? "data-done" : "data-error" }, text);
  if (withCancel) {
    const stop = el("button", { type: "button", class: "stop" }, "中止");
    stop.addEventListener("click", () => post("/api/sql/cancel", {}).catch(() => {}));
    box.append(" ", stop);
  }
  message.replaceChildren(box);
}

function setDataRunning(on) {
  const n = dataPanel.nodes;
  dataPanel.running = on;
  for (const b of [n.preview, n.applyButton, n.add, ...n.list.querySelectorAll("button.edit")]) b.disabled = on;
  n.running.hidden = !on;
  clearInterval(dataPanel.timer);
  if (on) {
    const started = Date.now();
    const tick = () => {
      const seconds = Math.floor((Date.now() - started) / 1000);
      n.elapsed.replaceChildren(el("span", { class: "spinner" }), ` 実行中（${seconds}秒）`);
    };
    tick();
    dataPanel.timer = setInterval(tick, 1000);
  }
}

function renderPreview(resp) {
  const { result } = dataPanel.nodes;
  const total = Number(resp.rows).toLocaleString("en-US");
  let headText = `試しに実行の結果: ${total} 行`;
  if (resp.rows > resp.head.length) headText = `試しに実行の結果: 全 ${total} 行のうち先頭 ${resp.head.length} 行`;
  const headLine = el("div", { class: "result-head" });
  headLine.append(el("b", {}, headText), " ", el("span", { class: "muted" }, "（まだ反映していません）"));
  const cols = el("div", { class: "cols muted" }, "列: ");
  for (const [c, t] of resp.columns) cols.append(el("span", {}, `${c} ${t}`));
  const nodes = [headLine, cols];
  if (resp.head.length) {
    const numeric = resp.columns.map(([, t]) => NUMERIC_TYPE.test(t));
    const table = el("table");
    const thead = el("thead");
    const hr = el("tr");
    resp.columns.forEach(([c], i) => hr.append(el("th", numeric[i] ? { class: "num" } : {}, c)));
    thead.append(hr);
    const tbody = el("tbody");
    for (const row of resp.head) {
      const tr = el("tr");
      row.forEach((v, i) => tr.append(el("td", numeric[i] ? { class: "num" } : {}, v === null ? "" : String(v))));
      tbody.append(tr);
    }
    table.append(thead, tbody);
    const wrap = el("div", { class: "data-preview" });
    wrap.append(table);
    nodes.push(wrap);
  }
  result.replaceChildren(...nodes);
}

function applySqlResponse(resp, name, wasNew) {
  const out = core.applySqlResult(state, meta, resp);
  meta = out.meta;
  state = out.state;
  for (const id of out.charts) {
    flowViews.delete(id);
    if (flowSelections.delete(id)) highlightFlowSelection(id);
    const history = ganttHistories.get(id);
    if (history) {
      history.selected.clear();
      history.colors.clear();
    }
  }
  for (const id of Object.keys(state.charts)) renderSettings(id);
  refresh(out.charts);
  if (wasNew) dataPanel.target = { name, new: false };
  setDataEditorHead();
  dataPanel.dirty = false;
  dataPanel.nodes.result.replaceChildren();
  renderDataList();
  showDataMessage(`${name} を適用しました（作り直したデータ: ${resp.rebuilt.join(", ")}）`, "done");
}

async function runSql(kind) {
  const target = dataPanel.target;
  if (!target || dataPanel.running) return;
  const n = dataPanel.nodes;
  const name = target.new ? n.name.value : target.name;
  const body = { data: name, new: target.new, sql: n.sql.value };
  if (kind === "apply") Object.assign(body, { charts: state.charts, marks: state.marks });
  n.message.replaceChildren();
  setDataRunning(true);
  let resp;
  try {
    resp = await post(`/api/sql/${kind}`, body);
  } catch (e) {
    resp = { error: `通信に失敗しました: ${e.message}` };
  } finally {
    setDataRunning(false);
  }
  if (resp.error) {
    showDataMessage(resp.error, "error", !!resp.busy);
    return;
  }
  if (kind === "preview") renderPreview(resp);
  else applySqlResponse(resp, name, target.new);
}

// ---------------------------------------------------------------------------
// 保存（P2）
// ---------------------------------------------------------------------------

function setupTools() {
  const tools = document.getElementById("page-tools");
  const input = el("input", { type: "text", placeholder: "保存先（.json）", "aria-label": "保存先" });
  const button = el("button", { type: "button" }, "保存");
  const msg = el("span", { class: "page-message", id: "page-message" });
  const dataToggle = el("button", {
    type: "button", id: "data-toggle", "aria-pressed": "false", "aria-controls": "data-panel",
  }, "データ");
  button.addEventListener("click", async () => {
    const path = input.value.trim();
    if (!path) {
      pageMessage("保存先（.json）を入力してください");
      return;
    }
    // 元画面の状態だけを保存する（ポップアップの複製・ポップアップ専用のグラフのマークは送らない）
    const charts = Object.fromEntries(Object.entries(state.charts).filter(([id]) => !core.isPopupInstance(id)));
    const marks = Object.fromEntries(Object.entries(state.marks).filter(([id]) => mainIds.has(id)));
    const body = { path, overwrite: false, charts, marks };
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
  tools.append(dataToggle, input, button, msg);
  setupDataPanel(dataToggle);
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
  mainIds = new Set(meta.config.layout.flat());
  setupTools();
  resizeObserver = new ResizeObserver((entries) => {
    for (const { target, contentRect } of entries) {
      const plot = target.classList.contains("js-plotly-plot") ? target : target.querySelector(".gantt-plot");
      if (!plot?.layout) continue;
      const id = target.closest(".panel").dataset.chart;
      const chart = state.charts[id];
      if (!chart) continue;
      const legend = chartLegend(chart, contentRect.width);
      const widthChanged = core.isGantt(chart.type) && plot.clientWidth !== plot._fullLayout?.width;
      const tiersStale = tierViews.has(target.id) && plot.clientWidth !== plot._fullLayout?.width;
      if (widthChanged || tiersStale || legend.orientation !== plot.layout.legend.orientation) {
        const resized = window.Plotly.relayout(plot, { legend, autosize: true });
        if (tierViews.has(target.id)) resized.then(() => setTimeout(() => layoutTiers(plot), 0));
      }
    }
  });
  const ids = Object.keys(state.charts).filter(id => mainIds.has(id));
  for (const id of ids) {
    renderSettings(id);
    resizeObserver.observe(document.getElementById(`body-${id}`));
  }
  document.addEventListener("keydown", (event) => {
    if (!popupState || event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    closePopup();
  }, true);
  refresh(ids);
  window.__explorer = { getState: () => state, apply, meta: () => meta };
}

init().catch((e) => pageMessage(`起動に失敗しました: ${e.message}`));
