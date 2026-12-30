// data_explorer のブラウザ側の純粋関数（DOM に触れない）。
// 状態 state = {charts: {<id>: 設定}, marks: {<id>: マーキング}, clientNotes: {<id>: [文字列]}}
// meta = Explorer.meta()（GET /api/meta）の応答。どの関数も引数を書き換えず、新しい値を返す。
// 仕様: .steering/20261127-data-explorer/design.md「画面（ブラウザ側）」の状態遷移の表、
//       tasklist.md「ブラウザ側の純粋関数」の表。

const INT_TYPES = new Set([
  "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
  "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
]);
const FLOAT_TYPES = new Set(["FLOAT", "DOUBLE"]);
const DATETIME_TYPES = new Set(["DATE", "TIMESTAMP"]);
// x_tick_angle（JSON 専用の表示項目）を持てる種類。サーバーの種類定義（tick_angle）と同じ。
// meta に種類定義を出さない制約のため JS にも持ち、食い違いは構造テストで検出する。
export const TICK_ANGLE_TYPES = new Set(["bar", "line", "pareto"]);

/** 横軸 x に列を複数（3列まで）指定できる種類（サーバーの `multi_x`）。 */
export const MULTI_X_TYPES = new Set(["bar", "pareto"]);
export const MAX_X_COLUMNS = 3;

/** 横軸の列の配列（外側から）。 */
export function xColumns(chart) {
  if (Array.isArray(chart?.x)) return [...chart.x];
  return typeof chart?.x === "string" ? [chart.x] : [];
}

/** 列の配列を設定の形にする（1列は文字列）。 */
const xValue = columns => (columns.length === 1 ? columns[0] : columns);

const isRemovedNote = note => note.startsWith("横軸 ") && note.includes("外しました");

export function isGantt(type) {
  return type === "gantt" || type === "gantt_sel";
}

// 単体テスト専用：meta.chart_references を持たない最小メタ情報のための条件の組の写し。
// 実際の画面は常に meta を受けるので使わない。サーバーの CHART_REFERENCES と同じ組（構造テストで照合）。
const FROM_VALUES = Object.fromEntries(
  ["bar", "line", "pareto"].map(t => [t, { kind: "mark", same_data: false }]));
const FROM_SELECTION = Object.fromEntries(
  ["gantt", "gantt_sel"].map(t => [t, { kind: "selection", same_data: true }]));
export const FALLBACK_CHART_REFERENCES = {
  bar: FROM_VALUES,
  line: FROM_VALUES,
  pareto: FROM_VALUES,
  flow: FROM_VALUES,
  table: { ...FROM_VALUES, flow: { kind: "flow", same_data: true } },
  gantt: FROM_VALUES,
  gantt_sel: FROM_SELECTION,
};

// 受け取る条件の種類（"mark"・"flow"・"selection"）。条件の組が無い・同じデータの要件を満たさない・
// 発信元が無いときは null。サーバーの `reference_kind` と同じ判定。
export function referenceKind(chart, source, meta) {
  if (!source) return null;
  const table = meta?.chart_references ?? FALLBACK_CHART_REFERENCES;
  const contract = table[chart.type]?.[source.type];
  return contract && (!contract.same_data || chart.data === source.data) ? contract.kind : null;
}

export function referenceAllowed(chart, source, meta) {
  return referenceKind(chart, source, meta) !== null;
}

// `id` の選択記述（kind が "flow"）を受け取るグラフの ID（charts の順）。
export function flowReceivers(charts, id, meta) {
  return Object.entries(charts)
    .filter(([, chart]) => (chart.ref || []).includes(id) && referenceKind(chart, charts[id], meta) === "flow")
    .map(([cid]) => cid);
}

// `id` が受け取っている選択記述を、ref の順に [参照元 ID, 選択] で返す。
export function receivedFlowSelections(charts, id, selections, meta) {
  const chart = charts[id];
  return (chart.ref || []).flatMap(ref => {
    const item = selections.get(ref);
    return item && referenceKind(chart, charts[ref], meta) === "flow" ? [[ref, item]] : [];
  });
}

export const GANTT_DEFAULT_LANE_LIMIT = 20;
export const GANTT_DEFAULT_HISTORY_COUNT = 5;
export const GANTT_ROLES = {
  start: "開始日時", end: "終了日時", equipment: "設備列", lot: "ロット列", operation: "工程列", mask: "マスク列",
  history_sequence: "履歴の作業順列", history_source: "履歴の出所列",
};
const GANTT_DEFAULT_COLUMNS = {
  start: "start_time", end: "end_time", equipment: "equipment", lot: "lot", operation: "operation", mask: "mask",
};

function ganttForData(meta, chart) {
  const defaults = chart.type === "gantt"
    ? { lane_limit: GANTT_DEFAULT_LANE_LIMIT, color_mode: "column", embedded_history: true }
    : { color_mode: "selection" };
  const gantt = { lane: "equipment", ...defaults, ...chart.gantt };
  if (chart.type === "gantt_sel") delete gantt.embedded_history;
  const names = allowedColumns(meta, chart.data).map(([name]) => name);
  for (const [role, name] of Object.entries(GANTT_DEFAULT_COLUMNS)) {
    if (!names.includes(gantt[role]) && names.includes(name) && (role !== "mask" || !gantt.mask)) {
      gantt[role] = name;
    }
  }
  for (const role of ["history_sequence", "history_source"]) {
    if (gantt[role] && !names.includes(gantt[role])) delete gantt[role];
  }
  if (Array.isArray(gantt.hover_columns)) {
    gantt.hover_columns = gantt.hover_columns.filter(name => names.includes(name) || name === gantt.mask);
  }
  return gantt;
}

export function ganttMaskAvailable(meta, chart) {
  return allowedColumns(meta, chart.data).some(([name]) => name === chart.gantt?.mask);
}
export const COLOR_LIMIT = 20;

export const LIGHT_PALETTE = [
  "#636efa", "#ef553b", "#00cc96", "#ab63fa", "#ffa15a",
  "#19d3f3", "#ff6692", "#b6e880", "#ff97ff", "#fecb52",
];
export const DARK_PALETTE = [
  "#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263",
];
export const OTHER_SERIES_COLOR = "#9c9c9c";

function clone(v) {
  return v === undefined ? undefined : structuredClone(v);
}

function isDecimal(t) {
  return /^DECIMAL\(\d+,\s*\d+\)$/.test(t);
}

export function isAllowedType(t) {
  return INT_TYPES.has(t) || FLOAT_TYPES.has(t) || DATETIME_TYPES.has(t) ||
    t === "VARCHAR" || t === "BOOLEAN" || isDecimal(t) || String(t).startsWith("ENUM(");
}

export function isNumericType(t) {
  return INT_TYPES.has(t) || FLOAT_TYPES.has(t) || isDecimal(t);
}

export function isDatetimeType(t) {
  return DATETIME_TYPES.has(t);
}

/** データの列（許可リストの型だけ）を [名前, 型] の配列で返す。 */
export function allowedColumns(meta, data) {
  const cols = (meta.schema && meta.schema[data]) || [];
  return cols.filter(([, t]) => isAllowedType(t));
}

export function columnType(meta, data, column) {
  const cols = (meta.schema && meta.schema[data]) || [];
  const hit = cols.find(([n]) => n === column);
  return hit ? hit[1] : null;
}

/** 折れ線で横軸が日時なら "range"、それ以外は "values"。 */
export function markKind(meta, chart) {
  if (chart.type === "line" && isDatetimeType(columnType(meta, chart.data, chart.x))) return "range";
  return "values";
}

function parseIntInRange(input, min, max) {
  if (typeof input === "number") {
    return Number.isInteger(input) && input >= min && input <= max ? input : null;
  }
  if (typeof input === "string") {
    const s = input.trim();
    if (!/^\d+$/.test(s)) return null;
    const v = Number(s);
    return v >= min && v <= max ? v : null;
  }
  return null;
}

/** 上位N: 1以上の整数なら input、それ以外は prev。 */
export function validateTopN(input, prev) {
  const v = parseIntInRange(input, 1, Number.MAX_SAFE_INTEGER);
  return v === null ? prev : v;
}

/** 前後の工程数: 1〜20の整数なら input、それ以外は prev。 */
export function validateSteps(input, prev) {
  const v = parseIntInRange(input, 1, 20);
  return v === null ? prev : v;
}

/** id の参照先を newRefs にしたとき循環するか。 */
export function hasCycle(charts, id, newRefs) {
  const refsOf = (cid) => (cid === id ? newRefs : ((charts[cid] && charts[cid].ref) || []));
  const stack = [...(newRefs || [])];
  const seen = new Set();
  while (stack.length) {
    const r = stack.pop();
    if (r === id) return true;
    if (seen.has(r) || !charts[r]) continue;
    seen.add(r);
    stack.push(...refsOf(r));
  }
  return false;
}

/** 変わったグラフと、参照の逆向きにたどった下流の全て（重複なし）。 */
export function affectedCharts(charts, changedId) {
  const out = [changedId];
  const seen = new Set(out);
  for (let i = 0; i < out.length; i++) {
    const cur = out[i];
    for (const [cid, c] of Object.entries(charts)) {
      if (!seen.has(cid) && (c.ref || []).includes(cur)) {
        seen.add(cid);
        out.push(cid);
      }
    }
  }
  return out;
}

export function colorInfo(meta, data, column) {
  return (meta.color_values || {})[`${data}.${column}`] || null;
}

/** 色分けに使える列か（値が20種類以下）。 */
export function colorUsable(meta, data, column) {
  const info = colorInfo(meta, data, column);
  return !!info && !info.over_limit && Number.isInteger(info.count) && info.count <= COLOR_LIMIT;
}

/** 差を選べるか（色分けがあり、値がちょうど2種類）。 */
export function diffSelectable(meta, chart) {
  if (chart.bar_mode === "stack" || !chart.color) return false;
  if (!colorUsable(meta, chart.data, chart.color)) return false;
  return colorInfo(meta, chart.data, chart.color).count === 2;
}

/** 差が選べない間（または差 OFF の間）の absdiff は value として扱う。 */
export function effectiveSort(meta, chart) {
  const sort = chart.sort || "value";
  if (sort === "absdiff" && !(chart.diff && diffSelectable(meta, chart))) return "value";
  return sort;
}

/** 同じ値・同じ組かを調べるキー。組（配列）は値ごとのキーの配列にする。 */
export function valueKey(v) {
  if (Array.isArray(v)) return JSON.stringify(v.map(valueKey));
  return v === null || v === undefined ? "\u0000null" : `${typeof v}:${String(v)}`;
}

/** 10進数の文字列を比べられる形にする（"007"→"7"、"1.50"→"1.5"、"-0"→"0"）。形が違えば null。 */
function canonDecimal(s) {
  const m = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(s.trim());
  if (!m) return null;
  const int = m[2].replace(/^0+(?=\d)/, "");
  const frac = (m[3] || "").replace(/0+$/, "");
  const body = frac ? `${int}.${frac}` : int;
  return body === "0" ? "0" : (m[1] === "-" ? "-" : "") + body;
}

/**
 * 設定ファイルの値（系列の順）とデータの値を、列の型に合わせて同一視するキー（サーバーの `_match_key` と同じ規則）。
 * 数値の列は数として比べ（2 と 2.0、"1.50" と 1.5）、それ以外は文字列で比べる（true と "true"）。
 */
function matchKey(v, type) {
  if (v === null || v === undefined || (typeof v === "number" && Number.isNaN(v))) return "\u0000null";
  if (isNumericType(type) && typeof v !== "boolean") {
    const c = canonDecimal(String(v));
    if (c !== null) return `n:${c}`;
    const n = Number(v);
    if (!Number.isNaN(n)) return `n:${String(n)}`;
  }
  return `s:${String(v)}`;
}

/** 色分け列の値 → 色。ライトテーマは common と同じ順番でパレットを繰り返す。 */
export function seriesColors(meta, data, column, palette = LIGHT_PALETTE) {
  const info = colorInfo(meta, data, column);
  const values = info && info.values ? [...info.values] : [];
  const order = ((meta.config && meta.config.series_order) || {})[column] || [];
  const type = columnType(meta, data, column);
  const ordered = [];
  const used = new Set();
  for (const o of order) {
    const hit = values.find((v) => matchKey(v, type) === matchKey(o, type));
    if (hit !== undefined && !used.has(valueKey(hit))) {
      ordered.push(hit);
      used.add(valueKey(hit));
    }
  }
  for (const v of values) if (!used.has(valueKey(v))) ordered.push(v);
  const out = new Map();
  ordered.forEach((v, i) => {
    const index = palette === LIGHT_PALETTE ? i % palette.length : i;
    out.set(valueKey(v), palette[index] || OTHER_SERIES_COLOR);
  });
  return { get: (v) => out.get(valueKey(v)) || OTHER_SERIES_COLOR, order: ordered };
}

function toDay(x) {
  if (x instanceof Date) return x.toISOString().slice(0, 10);
  if (typeof x === "number") return new Date(x).toISOString().slice(0, 10);
  return String(x).slice(0, 10);
}

/** ドラッグ範囲を日（YYYY-MM-DD）に丸める（ドラッグがかかった日を開始日〜終了日にする）。 */
export function roundRangeToDays(x0, x1) {
  let a = toDay(x0);
  let b = toDay(x1);
  if (a > b) [a, b] = [b, a];
  return { start: a, end: b };
}

/** 日時でない折れ線で、ドラッグ範囲 x0〜x1（カテゴリ軸の位置）にかかるカテゴリ。 */
export function rangeToCategories(categories, x0, x1) {
  // カテゴリ i の幅は [i−0.5, i+0.5]。ドラッグの範囲が少しでも重なるカテゴリを含める
  const lo = Math.floor(Math.min(x0, x1) - 0.5) + 1;
  const hi = Math.ceil(Math.max(x0, x1) + 0.5) - 1;
  const out = [];
  for (let i = Math.max(lo, 0); i <= Math.min(hi, categories.length - 1); i++) out.push(categories[i]);
  return out;
}

/** /api/chart に送る要求。 */
export function buildChartRequest(state, chartId) {
  const marks = {};
  for (const [cid, m] of Object.entries(state.marks || {})) {
    if (m !== null && m !== undefined) marks[cid] = clone(m);
  }
  return { chart: chartId, charts: clone(state.charts), marks };
}

function referencedBy(charts, id) {
  return Object.entries(charts).filter(([, c]) => (c.ref || []).includes(id)).map(([cid]) => cid);
}

function unmark(state, id) {
  delete state.marks[id];
}

export function updateGanttMark(state, id, key, next) {
  const previous = state.marks[id];
  if (JSON.stringify(previous?.[key] ?? null) === JSON.stringify(next ?? null)) return state;
  const mark = { ...previous };
  if (next) mark[key] = clone(next);
  else delete mark[key];
  const marks = { ...state.marks };
  if (Object.keys(mark).length) marks[id] = mark;
  else delete marks[id];
  return { ...state, marks };
}

export function selectionReceivers(charts, id, meta) {
  return referencedBy(charts, id).filter(receiver => charts[receiver].type === "gantt_sel" &&
    referenceAllowed(charts[receiver], charts[id], meta));
}

/** 状態遷移（design.md の状態遷移の表）。受け付けない操作は rejected に理由を入れ、state は元のまま。 */
export function applyOp(state, meta, op) {
  const id = op.chart;
  if (!state.charts || !state.charts[id]) {
    return { state, rejected: `グラフ ${id} がありません` };
  }
  const s = clone(state);
  s.marks = s.marks || {};
  s.clientNotes = s.clientNotes || {};
  const c = s.charts[id];
  switch (op.type) {
    case "setData": {
      const data = op.value;
      const cols = allowedColumns(meta, data);
      const names = cols.map(([n]) => n);
      const notes = [];
      c.data = data;
      if (c.type !== "table") {
        if (!isGantt(c.type) && names.length) {
          const old = xColumns(c);
          const kept = old.filter((n) => names.includes(n));
          const gone = old.filter((n) => !names.includes(n));
          if (!kept.length) {
            c.x = names[0];
            notes.push(`横軸 ${old.length ? old.join("・") : c.x} はデータ ${data} に無いため ${c.x} に変えました`);
          } else if (gone.length) {
            c.x = xValue(kept);
            notes.push(`横軸 ${gone.join("・")} はデータ ${data} に無いため外しました`);
          }
        }
        if (c.color && !names.includes(c.color)) {
          notes.push(`色分け ${c.color} はデータ ${data} に無いため「なし」にしました`);
          c.color = null;
          delete c.diff_order;
        }
        if (isGantt(c.type)) {
          c.gantt = ganttForData(meta, c);
        } else if (c.agg && c.agg !== "count") {
          const t = columnType(meta, data, c.agg_column);
          if (!t || !isNumericType(t)) {
            c.agg = "count";
            delete c.agg_column;
            notes.push("縦軸を件数に戻しました");
          }
        }
      } else {
        const kept = (c.columns || []).filter((n) => names.includes(n));
        if (kept.length) {
          c.columns = kept;
        } else {
          c.columns = names;
          notes.push(`表示列をデータ ${data} の全列にしました`);
        }
        if (c.table_filters) {
          c.table_filters = Object.fromEntries(Object.entries(c.table_filters).filter(([column]) => c.columns.includes(column)));
        }
        if (c.table_sort && !c.columns.includes(c.table_sort.column)) delete c.table_sort;
      }
      s.clientNotes[id] = notes;
      unmark(s, id);
      break;
    }
    case "setX": {
      const index = op.index ?? 0;
      const columns = xColumns(c);
      const remove = op.value === "" || op.value === undefined || op.value === null;
      const multi = MULTI_X_TYPES.has(c.type);
      if ((index > 0 && !multi) || index > columns.length || index >= MAX_X_COLUMNS ||
          (remove && (index === 0 || index === columns.length))) {
        return { state, rejected: "この横軸は変えられません" };
      }
      if (multi && !remove && columns.some((n, i) => i !== index && n === op.value)) {
        return { state, rejected: `列 ${op.value} はほかの横軸で選んでいます` };
      }
      if (remove) columns.splice(index, 1);
      else columns[index] = op.value;
      c.x = xValue(columns);
      if (s.clientNotes[id]) s.clientNotes[id] = s.clientNotes[id].filter(n => !isRemovedNote(n));
      unmark(s, id);
      break;
    }
    case "setColor":
      c.color = op.value === "" || op.value === undefined ? null : op.value;
      delete c.diff_order;
      break;
    case "setRef": {
      const refs = Array.isArray(op.value) ? [...op.value] : (op.value ? [op.value] : []);
      if (hasCycle(s.charts, id, refs)) {
        return {
          state,
          rejected: `参照が循環するため、${id} の参照先を ${refs.join("・")} にできません`,
        };
      }
      const bad = refs.filter((r) => !referenceAllowed(c, s.charts[r], meta));
      if (bad.length) {
        return { state, rejected: `${bad.join("・")} は参照先にできません（前後工程・テーブル・ガント）` };
      }
      if (c.type === "gantt_sel" && refs.length > 1) {
        return { state, rejected: "直近作業ガントの参照先は1件まで指定できます" };
      }
      if (c.type === "gantt_sel" && JSON.stringify(c.ref || []) !== JSON.stringify(refs)) unmark(s, id);
      c.ref = refs;
      break;
    }
    case "setBarMode":
      if (!["bar", "pareto"].includes(c.type) || !["group", "stack"].includes(op.value)) {
        return { state, rejected: "この配置は選べません" };
      }
      c.bar_mode = op.value;
      if (op.value === "stack") {
        c.diff = false;
        if (c.sort === "absdiff") c.sort = "value";
      }
      break;
    case "setTableFilter": {
      if (c.type !== "table" || !c.columns.includes(op.column) || typeof op.value !== "string") {
        return { state, rejected: "表示列と絞り込み文字列を指定してください" };
      }
      c.table_filters = { ...c.table_filters, [op.column]: op.value };
      if (!op.value) delete c.table_filters[op.column];
      break;
    }
    case "cycleTableSort": {
      if (c.type !== "table" || !c.columns.includes(op.column)) {
        return { state, rejected: "表示されている列を選んでください" };
      }
      const current = c.table_sort?.column === op.column ? c.table_sort.direction : null;
      if (current === "desc") delete c.table_sort;
      else c.table_sort = { column: op.column, direction: current === "asc" ? "desc" : "asc" };
      break;
    }
    case "setSort":
      c.sort = op.value;
      break;
    case "setTopN":
      c.top_n = validateTopN(op.value, c.top_n ?? 30);
      break;
    case "setSteps":
      c.steps = validateSteps(op.value, c.steps ?? 5);
      break;
    case "setGanttColumn":
      if (!isGantt(c.type) || !Object.hasOwn(GANTT_ROLES, op.column)) {
        return { state, rejected: "ガントの設定列を指定してください" };
      }
      if (op.column === "mask" && c.gantt.mask !== op.value && !ganttMaskAvailable(meta, c)) {
        const old = c.gantt.mask;
        if (Array.isArray(c.gantt.hover_columns)) c.gantt.hover_columns = c.gantt.hover_columns.filter(name => name !== old);
      }
      if (c.gantt[op.column] !== op.value) unmark(s, id);
      if (op.value) c.gantt[op.column] = op.value;
      else delete c.gantt[op.column];
      break;
    case "setGanttLane":
      if (!isGantt(c.type) || !["equipment", "lot", "mask"].includes(op.value)
        || (op.value === "mask" && !ganttMaskAvailable(meta, c))) {
        return { state, rejected: "この表示単位は選べません" };
      }
      c.gantt.lane = op.value;
      break;
    case "setGanttHistoryCount":
      if (isGantt(c.type) && Number.isSafeInteger(op.value) && op.value >= 1) {
        c.gantt.history_count = op.value;
      }
      break;
    case "setGanttLaneLimit":
      if (isGantt(c.type) && Number.isSafeInteger(op.value) && op.value >= 1) {
        c.gantt.lane_limit = op.value;
      } else if (c.type === "gantt_sel" && op.value === "") {
        delete c.gantt.lane_limit;
      }
      break;
    case "setGanttDisplay":
      if (!isGantt(c.type)) return { state, rejected: "ガントの表示設定を指定してください" };
      if (op.key === "color_mode" && ["column", "selection"].includes(op.value)) {
        c.gantt.color_mode = op.value;
      } else if (op.key === "embedded_history" && c.type === "gantt" && typeof op.value === "boolean") {
        c.gantt.embedded_history = op.value;
      } else if (op.key === "hover_columns" || op.key === "range") {
        if (op.value === null) delete c.gantt[op.key];
        else c.gantt[op.key] = [...op.value];
      }
      break;
    case "setDiff":
      c.diff = !!op.value && diffSelectable(meta, c);
      break;
    case "setAgg":
      c.agg = op.value;
      if (op.value === "count") delete c.agg_column;
      else if (op.column !== undefined) c.agg_column = op.column;
      break;
    case "setAggColumn":
      c.agg_column = op.value;
      break;
    case "setType": {
      const type = op.value;
      const by = referencedBy(s.charts, id).filter(cid =>
        s.charts[cid].type !== "gantt_sel" && !referenceAllowed(s.charts[cid], { ...c, type }, meta));
      if (by.length) {
        return {
          state,
          rejected: `${id} は ${by.join("・")} から参照されているため、${type === "gantt" ? "ガント" : "前後工程・テーブル"}にはできません`,
        };
      }
      const prevType = c.type;
      c.type = type;
      if (!["bar", "pareto"].includes(type)) delete c.bar_mode;
      if (!TICK_ANGLE_TYPES.has(type)) delete c.x_tick_angle;
      const names = allowedColumns(meta, c.data).map(([n]) => n);
      if (!MULTI_X_TYPES.has(type) && Array.isArray(c.x)) {
        const [first, ...rest] = c.x;
        c.x = first;
        if (rest.length) {
          s.clientNotes[id] = [...(s.clientNotes[id] || []),
            `横軸 ${rest.join("・")} を外しました（棒・パレート図以外は1列）`];
        }
      }
      if (type === "bar") {
        c.sort = c.diff && diffSelectable(meta, c) ? "absdiff" : "value";
        c.top_n = c.top_n ?? 30;
      }
      if (type === "pareto") c.top_n = c.top_n ?? 30;
      if (type === "flow") c.steps = c.steps ?? 5;
      if (isGantt(type)) {
        if (type !== prevType && isGantt(prevType)) {
          delete c.gantt.color_mode;
          delete c.gantt.lane_limit;
        }
        c.gantt = ganttForData(meta, c);
      } else if (type === "table") {
        if (!c.columns || !c.columns.length) c.columns = names;
      } else if (prevType === "table") {
        delete c.table_filters;
        delete c.table_sort;
        c.x = c.x || (c.columns && c.columns[0]) || names[0];
        c.color = null;
      } else if (isGantt(prevType) && !names.includes(c.x)) {
        c.x = names[0];
      }
      unmark(s, id);
      break;
    }
    case "click": {
      const cur = (s.marks[id] && s.marks[id].values) || [];
      let next;
      if (op.additive) {
        const k = valueKey(op.value);
        next = cur.some((v) => valueKey(v) === k)
          ? cur.filter((v) => valueKey(v) !== k)
          : [...cur, op.value];
      } else {
        next = [op.value];
      }
      if (next.length) s.marks[id] = { values: next };
      else unmark(s, id);
      break;
    }
    case "dblclickBlank":
      unmark(s, id);
      break;
    case "select": {
      const r = op.range;
      if (Array.isArray(r)) {
        if (r.length) s.marks[id] = { values: [...r] };
        else unmark(s, id);
      } else if (r && r.values) {
        if (r.values.length) s.marks[id] = { values: [...r.values] };
        else unmark(s, id);
      } else if (r && r.start && r.end) {
        s.marks[id] = { start: r.start, end: r.end };
      }
      break;
    }
    default:
      return { state, rejected: `操作 ${op.type} は使えません` };
  }
  if (op.type === "setData" || op.type === "setType") {
    for (const [cid, chart] of Object.entries(s.charts)) {
      const bad = (chart.ref || []).find(ref => s.charts[ref]?.type === "flow" &&
        !referenceAllowed(chart, s.charts[ref], meta));
      if (bad) {
        return { state, rejected: `${cid} の参照 ${bad} を外してから変更してください（前後工程は同じデータの明細表だけ）` };
      }
    }
  }
  const previous = state.charts[id];
  const linkageChanged = previous.data !== c.data || previous.type !== c.type ||
    JSON.stringify(previous.ref || []) !== JSON.stringify(c.ref || []) ||
    (op.type === "setGanttColumn" && previous.gantt?.[op.column] !== c.gantt[op.column]);
  if (linkageChanged) {
    for (const cid of affectedCharts(s.charts, id)) {
      const chart = s.charts[cid];
      if (chart.type === "gantt_sel" || (cid === id && state.charts[id].type === "gantt_sel")) {
        const refs = (chart.ref || []).filter(ref => referenceAllowed(chart, s.charts[ref], meta));
        if (refs.length !== (chart.ref || []).length) chart.ref = refs;
        if (cid !== id) unmark(s, cid);
      }
    }
  }
  return { state: s, rejected: null };
}

/** マーキングの表示文（「マーキング中: …」）。 */
export function markingLabel(mark) {
  if (!mark) return "";
  if (mark.values) {
    const text = (v) => (v === null ? "(NULL)" : String(v));
    return "マーキング中: " + mark.values.map((v) => (Array.isArray(v) ? v.map(text).join(" / ") : text(v))).join(", ");
  }
  if (mark.start) return `マーキング中: ${mark.start}〜${mark.end}`;
  return "";
}

const sameKeys = (a, b, n) => { for (let k = 0; k < n; k++) if (a[k] !== b[k]) return false; return true; };
const outer = (text, width, measure) => shorten(text, width - 6, measure) || (measure("…") <= width - 1 ? "…" : "");
function shorten(text, width, measure) {
  if (measure(text) <= width) return text;
  const chars = [...text];
  for (let n = chars.length - 1; n >= 0; n--) {
    const s = chars.slice(0, n).join("") + "…";
    if (measure(s) <= width) return s;
  }
  return "";
}
const kept = (s, text) => (s === text ? Infinity : [...s].length - 1);
/**
 * 横軸が複数列のときの段の目盛り（design.md「段の目盛り」）。DOM に触れない。
 * cats: 組ごとの {labels: 表示文字の配列, keys: 値の要素ごとの valueKey}。grouped: 棒なら true。
 * length: 横軸の幅 px、range: 表示中の範囲、measure(text): 文字の幅 px。
 * 戻り値の ticks は最も内側の目盛り（位置 → 文字）、tiers は外側の段、lines はまとまりの境
 * （y・top・bottom は軸から下向きの px）。
 */
export function xTierLayout(cats, { grouped, length, range, angle, measure }) {
  const GAP = 6, TIER = 18, MAX = 96;
  const labels = cats.map(c => c.labels), keys = cats.map(c => c.keys); // 境は値のキーで決め、文字は表示だけに使う
  const levels = labels[0].length, inner = levels - 1;
  const step = length / (range[1] - range[0]);
  const px = i => (i - range[0]) * step;
  const first = Math.max(0, Math.ceil(range[0])), last = Math.min(labels.length - 1, Math.floor(range[1]));
  const visible = []; for (let i = first; i <= last; i++) visible.push(i);
  if (!visible.length) return { ticks: new Map(), tiers: [], lines: [], standoff: 8 + inner * TIER + 16 };
  const runs = n => { const out = [];
    for (const i of visible) { const r = out.at(-1);
      if (r && sameKeys(keys[r.a], keys[i], n)) r.b = i; else out.push({ a: i, b: i }); }
    return out.map(r => ({ ...r, left: Math.max(0, px(r.a - .5)), right: Math.min(length, px(r.b + .5)) })); };
  const thin = (level, bounds) => {
    const text = i => labels[i][level], out = new Map();
    const short = visible.map(i => shorten(text(i), step - GAP, measure));
    if (visible.every((i, k) => kept(short[k], text(i)) >= 4)) { visible.forEach((i, k) => out.set(i, short[k])); return out; }
    for (const r of bounds) {
      let edge = r.left + 2, any = false;
      for (let i = r.a; i <= r.b; i++) {
        const s = shorten(text(i), MAX, measure), w = measure(s);
        if (px(i) - w / 2 >= edge && px(i) + w / 2 <= r.right - 2) { out.set(i, s); edge = px(i) + w / 2 + GAP; any = true; }
      }
      if (any) continue;
      const i = Math.floor((r.a + r.b) / 2);
      const s = shorten(text(i), 2 * Math.min(px(i) - r.left, r.right - px(i)) - GAP, measure);
      if (kept(s, text(i)) >= 1) out.set(i, s);
    }
    return out;
  };
  const whole = [{ a: first, b: last, left: 0, right: length }];
  let ticks, innerHeight = 16;
  if (angle === 0) ticks = thin(inner, grouped ? runs(inner) : whole);
  else {
    const rad = Math.abs(angle) * Math.PI / 180, sin = Math.sin(rad), cos = Math.cos(rad);
    const texts = visible.map(i => shorten(labels[i][inner], MAX, measure));
    const w = Math.max(...texts.map(measure));
    const every = Math.max(1, Math.ceil(Math.min(14 / (step * sin), cos > .01 ? (w + GAP) / (step * cos) : Infinity)));
    ticks = new Map(visible.map((i, k) => [i, texts[k]]).filter((_, k) => k % every === 0));
    innerHeight = Math.ceil(w * sin + 14 * cos);
  }
  const tiers = [], lines = [];
  for (let level = inner - 1; level >= 0; level--) {
    const y = innerHeight + 6 + (inner - 1 - level) * TIER;
    if (grouped) for (const r of runs(level + 1)) {
      const s = (level === 0 ? outer(labels[r.a][0], r.right - r.left, measure) : shorten(labels[r.a][level], r.right - r.left - GAP, measure));
      if (s && (level === 0 || kept(s, labels[r.a][level]) >= 1)) tiers.push({ level, x: (r.left + r.right) / 2, y, text: s });
    } else if (level === 0) for (const i of visible) {
      const s = outer(labels[i][0], step, measure); if (s) tiers.push({ level, x: px(i), y, text: s });
    } else for (const [i, s] of thin(level, whole)) tiers.push({ level, x: px(i), y, text: s });
  }
  if (grouped) {
    const depth = level => innerHeight + 6 + (inner - level) * TIER;
    const top = angle === 0 || Math.abs(angle) === 90 ? 0 : innerHeight + 4;
    const at = new Map();
    for (let level = inner - 1; level >= 0; level--) for (const r of runs(level + 1)) if (r.right - r.left >= 4) for (const x of [r.left, r.right]) at.set(x, depth(level));
    for (const [x, bottom] of at) lines.push({ x, top, bottom });
  }
  return { ticks, tiers, lines, standoff: 8 + inner * TIER + (ticks.size ? 0 : innerHeight) };
}
/** Plotly のラベル・ホバーに渡す文字列のエスケープ。 */
export function escapeLabel(text) {
  return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** 横軸のラベルを20文字で切る。 */
export function shortLabel(text, max = 20) {
  const s = String(text);
  return s.length > max ? s.slice(0, max - 1) + "…" : s;
}

// ---------------------------------------------------------------------------
// データの欄（SQL データ。.steering/20261206-data-explorer-sql-dataset/design.md 8.1・9.1）
// ---------------------------------------------------------------------------

const DATASET_KIND_LABELS = { parquet: "Parquet", union: "union", sql: "SQL" };

/** データの欄の表の行（定義の順）。行数は3桁区切り、定義元は 9.1 の書き方。 */
export function datasetTableRows(meta) {
  return Object.entries(meta.datasets || {}).map(([name, d]) => {
    let origin = "設定ファイル";
    if (d.origin === "screen") origin = "画面で追加（未保存）";
    else if (d.edited) origin = "画面で書き換え（未保存）";
    else if (d.file) origin = `設定ファイル（${d.file}）`;
    return {
      name,
      kind: d.kind,
      kindLabel: DATASET_KIND_LABELS[d.kind] || d.kind,
      rows: Number(d.rows || 0).toLocaleString("en-US"),
      origin,
      editable: d.kind === "sql",
    };
  });
}

/**
 * 適用の応答を meta・state に反映する。作り直したデータを使うグラフと、それを参照するグラフの ID を返す。
 * それらのガントの起点（marks[id].selection と控えの input）は消し、値のマーキングは残す（K22・G7b）。
 */
export function applySqlResult(state, meta, response) {
  const rebuilt = new Set(response.rebuilt || []);
  const nextMeta = {
    ...meta,
    schema: clone(response.schema),
    color_values: clone(response.color_values),
    datasets: clone(response.datasets),
  };
  const ids = [];
  const seen = new Set();
  for (const [cid, chart] of Object.entries(state.charts)) {
    if (!rebuilt.has(chart.data)) continue;
    for (const id of affectedCharts(state.charts, cid)) {
      if (!seen.has(id)) {
        seen.add(id);
        ids.push(id);
      }
    }
  }
  let next = state;
  for (const id of ids) {
    next = updateGanttMark(next, id, "selection", null);
    next = updateGanttMark(next, id, "input", null);
  }
  return { meta: nextMeta, state: next, charts: ids };
}

// ---------------------------------------------------------------------------
// ポップアップ（#79。.steering/20261208-data-explorer-chart-popup/design.md「ブラウザー」）
// ---------------------------------------------------------------------------

/** 複製の ID の予約接頭辞（config.py の POPUP_PREFIX と同じ）。 */
export const POPUP_PREFIX = "__popup__.";

export function isPopupInstance(id) {
  return typeof id === "string" && id.startsWith(POPUP_PREFIX);
}

/**
 * 元画面の charts に、`layout`（popups.<起点>.layout）の各 X の複製 `__popup__.X` を足した新しい charts。
 * 古い複製は捨てる。ref はポップアップ内の ID だけ複製に付け替える（gantt_sel は [] ＝サーバーが起点に置き換える）。
 * 通常ガントの複製は埋め込みの直近作業を出さない。
 */
export function popupCharts(charts, layout) {
  const out = {};
  for (const [id, chart] of Object.entries(charts)) {
    if (!isPopupInstance(id)) out[id] = clone(chart);
  }
  const ids = new Set(layout.flat());
  for (const id of ids) {
    const copy = clone(charts[id]);
    copy.ref = copy.type === "gantt_sel" ? []
      : (copy.ref || []).map(ref => (ids.has(ref) ? POPUP_PREFIX + ref : ref));
    if (copy.type === "gantt") copy.gantt = { ...copy.gantt, embedded_history: false };
    out[POPUP_PREFIX + id] = copy;
  }
  return out;
}

/** 複製の /api/chart の要求（buildChartRequest に popup {origin, match?, range?} を足す）。 */
export function popupRequest(state, instanceId, popup) {
  const req = buildChartRequest(state, instanceId);
  const body = { origin: popup.origin };
  if (popup.match !== undefined && popup.match !== null) body.match = clone(popup.match);
  if (popup.range !== undefined && popup.range !== null) body.range = [...popup.range];
  req.popup = body;
  return req;
}

const HEADING_LIMIT = 5;

/** ポップアップの見出し（起点のグラフ名 ／ 条件）。condition は {columns, values} か {pending: N}。 */
export function popupHeading(chart, originId, condition) {
  const name = chart?.title || originId;
  if (!condition || condition.columns === undefined) {
    return `${name} ／ 起点 ${condition?.pending ?? 0} 件`;
  }
  const text = v => (v === null || v === undefined ? "(NULL)" : String(v));
  const seen = new Set();
  const rows = [];
  for (const row of condition.values) {
    const key = JSON.stringify(row.map(v => (v === null || v === undefined ? null : [typeof v, String(v)])));
    if (seen.has(key)) continue;
    seen.add(key);
    rows.push(row);
  }
  const single = condition.columns.length === 1;
  const shown = rows.slice(0, HEADING_LIMIT).map(row =>
    single ? text(row[0]) : `(${row.map(text).join(", ")})`);
  const rest = rows.length - shown.length;
  const head = single ? condition.columns[0] : `(${condition.columns.join(", ")})`;
  return `${name} ／ ${head} = ${shown.join(", ")}${rest > 0 ? ` ほか ${rest} 件` : ""}`;
}

function periodMs(value) {
  return Date.parse(String(value).replace(" ", "T") + "Z");
}
function periodText(ms) {
  const iso = new Date(ms).toISOString();
  return iso.endsWith(".000Z") ? iso.slice(0, 19) : iso.slice(0, -1);
}
const MIN_PERIOD_MS = 60 * 1000;

function scalePeriod([start, end], factor) {
  const a = periodMs(start);
  const b = periodMs(end);
  const center = (a + b) / 2;
  const width = Math.max((b - a) * factor, Math.min(MIN_PERIOD_MS, b - a));
  return [periodText(Math.round(center - width / 2)), periodText(Math.round(center + width / 2))];
}

/** 期間バーの「広げる」：中心を保って幅を 2 倍。 */
export function widenPeriod(range) {
  return scalePeriod(range, 2);
}

/** 期間バーの「狭める」：中心を保って幅を 1/2（1 分未満にしない）。 */
export function narrowPeriod(range) {
  return scalePeriod(range, 0.5);
}

/** 範囲（[開始, 終了] か null）の両端を合わせた範囲。null は無視し、全部 null なら null。 */
export function unionRange(ranges) {
  let lo = null;
  let hi = null;
  for (const range of ranges) {
    if (!range) continue;
    const [a, b] = range.map(periodMs);
    if (lo === null || a < lo[0]) lo = [a, range[0]];
    if (hi === null || b > hi[0]) hi = [b, range[1]];
  }
  return lo && hi ? [lo[1], hi[1]] : null;
}

/** 棒・パレートのマークに value を足す（解除しない）。既にあれば同じ state を返す。 */
export function addMark(state, chartId, value) {
  const current = state.marks?.[chartId]?.values || [];
  const key = valueKey(value);
  if (current.some(v => valueKey(v) === key)) return state;
  return { ...state, marks: { ...state.marks, [chartId]: { values: [...current, value] } } };
}
