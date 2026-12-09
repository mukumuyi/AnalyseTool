# 技術仕様書

## テクノロジースタック

| 分類 | 採用技術 | 用途 |
| --- | --- | --- |
| 言語 | Python（`.python-version`で3.10系に固定） | 全ツール共通 |
| パッケージ管理 | uv（`pyproject.toml`/`uv.lock`） | 依存管理・実行 |
| データエンジン | DuckDB | 大規模データのSQLによる読み込み・フィルタ・結合・集計 |
| クエリ言語 | SQL（DuckDB上で実行） | `prepare`/`process`/`analyze`における加工・集計の主要手段 |
| データ形式 | Parquet | 入力データ・中間ファイルの標準形式 |
| データ処理（小規模） | pandas | 集計後の小さいデータの整形・可視化直前のデータ受け渡し |
| データ書き出し（生成） | pyarrow | `generate_sample_data`でnumpy配列から型を制御しつつParquetへチャンク単位で追記書き込み |
| データ生成 | numpy | サンプルデータ生成のベクトル化演算 |
| 可視化 | Plotly | 自己完結HTMLレポート（`fig.write_html()`） |
| 可視化（大量点） | WebGL（Plotlyの`scattergl`） | 散布図等で大量点でもインタラクティブに描画するための既定レンダラ |
| 可視化（対話型の探索ツール） | JavaScript＋plotly.js（直接利用） | ローカルサーバーから集計結果を受け取り、ブラウザ側で描画・操作する画面 |
| Lint/フォーマット | ruff | コーディング規約の自動チェック・整形 |
| 型チェック | mypy | 静的型チェック |
| テスト | pytest | ユニットテスト |
| テスト（ブラウザ側） | `node --test`（Node は任意） | ブラウザ側 JavaScript の純粋関数のテスト。Node が無い環境では skip |

## 主要な技術選定の判断根拠

### DuckDB + Parquetを大規模データ処理の標準にする

`prepare.py`/`process.py`はDuckDB（SQL）を第一選択にし、pandasには集計済み・
絞り込み済みの小さいデータだけを渡す。

**判断理由**: `ER_DuckDB`という別プロジェクトでの実測で、同一の集計処理を
DuckDB+Parquetとpandas+CSVで比較したところ、DuckDB側が数百〜千倍高速だった。
数百万〜数億行という想定データ量では、全件をpandasのDataFrameへロードして
から加工する方式は現実的でない。

### WebGL（Plotly `scattergl`）を大量データ描画の既定にする

大量データのインタラクティブ描画にはPlotlyのWebGL（`scattergl`）を既定とし、
**DuckDB-Wasm + Canvas（ブラウザ側でDuckDBを実行し、生データに都度SQLを
投げる方式）は今は採用しない**。将来ニーズが変わったときの拡張候補として
判断根拠を残す。

| | WebGL（`scattergl`）採用 | DuckDB-Wasm + Canvas（不採用） |
| --- | --- | --- |
| 重い処理の場所 | Python側（DuckDB）で集計済みデータをHTMLに埋め込み、ブラウザは描画のみ | ブラウザ側でDuckDBを実行し、生Parquetに都度SQLを実行 |
| できること | パン・ズーム・ホバー・凡例トグルなど「見せ方の操作」 | グルーピング変更・再集計などの「問い直し（再クエリ）」 |
| 配布 | 自己完結HTML1枚、`file://`でそのまま開ける | wasm/JS/Parquet一式が必要。`file://`だとfetchがCORSでブロックされがちで簡易サーバーが要ることが多い |
| 実装コスト | `fig.write_html()`で完結。既存のPythonスタックのまま | JS/WASMのグルーコードを自前実装。技術スタックが増える |

**判断理由**: 本プロジェクトは「`analyze.py`で可視化用に集計・サンプリング
してから`visualize.py`に渡す」設計を前提にしている。この前提では、ブラウザ
は軽量化済みデータをきれいに描画できればよく、`scattergl`で十分。
DuckDB-Wasmが活きるのは「事前集計をせず生データに対してブラウザ側でその場
でクエリを投げ直したい」という、今とは異なるユースケース（ミニBIツールに
近いもの）で、実装・配布の手間も一段重くなる。

**再検討する条件**: 「スクリプトを再実行せず、レポートを開いたままフィルタ
条件を変えて何度も掘り下げたい」というニーズが強くなったら、
DuckDB-Wasm+Canvasへの切り替えを検討する。

**対話型の探索ツールの例外**: 上の再検討条件に当たるツール（画面を開いたまま
条件を変えて何度も集計し直すもの）は、DuckDB-Wasm の代わりに、`127.0.0.1`
だけで待ち受けるローカルサーバー（標準ライブラリの`http.server`）を起動し、
Python 側の DuckDB に操作のたびに問い合わせる方式で作ってよい。
理由: wasm 一式の配布や`file://`での CORS の問題を避けられ、既存の DuckDB
の SQL・テストの仕組みをそのまま使えるため。範囲は単一ユーザー・ローカル実行に
限り、次の安全対策を必須とする。

- `Host`ヘッダの検査（DNS リバインディングの対策）
- 書き込みを伴う`POST`は`Content-Type: application/json`と、起動ごとに作るトークンの照合（CSRF の対策）
- 書き込み先の拡張子・権限の事前確認
- 利用者が書いた SELECT 文（SQL データ）をブラウザから受け付けるときは、上の安全対策を
  通った要求だけを受け、DuckDB が SELECT と判定する文1つに限る。Parquet をすべて
  読み込んだ後に DuckDB の外部アクセス（`enable_external_access`）を止め、SQL データ・
  計算列・行の絞り込みがファイル・ネットワークに触れないようにする。DB 全体の状態を
  変える関数（ログ・プロファイルの設定、チェックポイントなど）は、実行する前に
  構文木で調べて誤りにする

起動時の加工は、全 Parquet を読み込んだ後、データを依存の順（SQL データの参照・
結合データの結合元）に1件ずつ完成させる。画面で SQL データを適用したときは、そのデータと
依存するデータだけを起動ごとの作業用 DB に作り直し、検査に通ったら一度に差し替える
（全部反映するか、何も反映しないか）。

## Data Explorer の描画部品とグラフ間連携

各グラフは `charts` に ID とデータ取得方法を持ち、`layout` が配置先を決める。取得処理は SQL で対象行を選び、描画部品が解釈できる形にそろえる。表示の割り当ては取得した行をレーン、色、軸、ホバーに割り当てる。通常ガント（`gantt`）と直近作業ガント（`gantt_sel`）はいずれも同じ区間描画を使う。

```mermaid
flowchart LR
  B["棒・パレート"] -->|カテゴリ| M["マークを発信し、ref で受信"]
  L["折れ線"] -->|カテゴリ・日付範囲| M
  F["前後工程"] -->|明細の選択記述| M
  G["通常・直近作業ガント"] -->|作業行・表示期間| M
  M --> B & L & F
  M --> Q["通常の区間／直近作業の装置の区間"]
  Q --> P["共通ガント描画"]
  G --- P
  M --> T["明細表"]
```

| 部品 | 発信する条件 | 受信と取得 | 移行 |
| --- | --- | --- | --- |
| 棒 | カテゴリ値 | 値・日付で対象行を絞って集計 | #81 済 |
| 折れ線 | カテゴリ値、日付範囲 | 値・日付で絞り、横軸順に集計 | #81 済 |
| パレート | カテゴリ値 | 値・日付で絞ってカテゴリ集計し、順位と累積を得る | #81 済 |
| 通常ガント | 作業行、表示期間 | 値で対象行を絞り、日時範囲と重なる区間を取得 | #80 済 |
| 直近作業ガント | 作業行、表示期間 | 同じデータの起点と表示期間から直近作業の装置を求め、その装置の該当区間を取得 | #80 済 |
| 明細表 | 受信のみ | 値・日付・同じデータの行選択（前後工程の選択記述）で抽出 | #82 済 |
| 前後工程 | 棒の位置・工程・系列を特定する選択記述 | 直接参照の同じ横軸の値を基準工程にし、他の条件で抽出。従来方式と作業順方式を持つ | #82 済 |

発信元の `marks` と受信先の `ref` を対応付ける。型ごとの条件の組を定義し、候補表示と実行時の検査に使う。値と日付の条件は参照をたどり AND で適用する。行選択は同じデータだけで解決する。履歴は直接参照するガントの起点と実際の表示期間を使い、発信元を抽出した装置やロットの条件は履歴の区間に再適用しない。作業を保存する場合は行番号とサーバーの照合値を持ち、再起動後に同じ作業と確認できた起点を復元する。表示期間は日付範囲の絞り込みとは別の条件として扱い、ズーム通知は同値を除外してまとめる。

**種別定義**（`config.py` の `CHART_TYPE_SPECS`）が、種類ごとの発信（`emits`）・受信（`receives`）・取得方法（`fetch`）・応答の種類（`response_kind`）・折れ線の日時軸での範囲発信（`range_on_datetime_x`）・JSON 専用の `x_tick_angle`（`tick_angle`）を1か所に持つ。条件の組 `CHART_REFERENCES` と `GET /api/meta` の `chart_references` はこの表から導き、`analyze.py` は `emits_marks`・`mark_kind_for`・`fetch`（`_Query` のメソッド名）を引く。新しい種類から棒などを参照できるようにするには、その種類を `CHART_TYPE_SPECS` に登録して `receives` に値・日付の条件（`mark`）を足し、取得方法の中で `active_conditions` の結果を自分の SQL に適用する。条件の組は自動で導かれるので、別に書き足さない。ブラウザーの `explorer_core.js` には、`meta` を持たない単体テストのための代替表（`FALLBACK_CHART_REFERENCES`）と `x_tick_angle` の対象（`TICK_ANGLE_TYPES`）、折れ線の範囲判定（`markKind`）が残り、食い違いは構造テストで検出する。

**折れ線の日付範囲**は、ブラウザーの折れ線部品が範囲選択を日単位（`roundRangeToDays`、開始≤終了）に丸め、`marks` に `{start, end}` で置く。サーバーは両端を含む日単位（`>= start AND < end + 1日`）の条件として受信先に適用する。折れ線自身は自分の範囲マークでは絞らない。

**棒・折れ線・パレートの描画部品**（`explorer.js` の `categoryFigure`・`lineFigure`）は、自分の DOM（`body-<id>`）・設定・応答・marks だけを受け取り `{data, layout, values}` を返す。系列の色だけは、読み取り専用の共有入力として `meta`（`seriesColorFn` 経由）を使う。イベントは `bindCategoryEvents`・`bindLineEvents`・`bindFlowEvents` が返すハンドラーで、結線はパネルごとに1回、イベント時点の種類で振り分ける。発信は `emit`（グラフ ID を閉じ込めた `later`）で、再取得は `apply` → `affectedCharts` → `refresh` が行う。

ガントの選択で表を絞る機能を追加するときは、表の受信定義に同一データの行選択とその抽出処理を登録する。前後工程の棒に対応する明細が数万行ある場合は棒の選択記述だけを送り、サーバーで副問い合わせにより抽出する。図と表は移行先の契約を示す。#80 はガントの連携で契約を実証し、#81 は棒・折れ線・パレートと保存、#82 は明細表・前後工程と全種別の互換比較を扱い、完了した。

**前後工程・明細表の種別定義（#82）**は、上の項目に加えて `own_columns`（取得前に検査する自分の列。`x` か明細表の `columns`）・`empty`（データ 0 行のときの応答を作る `_Query` のメソッド名）・`logs_in_fetch`（取得方法が作業ログの範囲を自分で持つ。前後工程）・`selection_rows`（発信する選択記述を同じデータの行 ID の副問い合わせに変える `_Query` のメソッド名）を持つ。前後工程は `fetch="fetch_flow"`・`empty="empty_flow"`・`selection_rows="selected_flow_rows"`、明細表は `fetch="run_table"`・`empty="empty_table"` で、`_Query.run` は種別名で分岐せず種別定義を引く。

明細表は受信定義の `flow`（同じデータ）で前後工程の選択記述を受ける。選択記述は要求の `flow_selections` で送り、保存しない（`marks` には書けない）。`received_selection_rows` が直接の参照元のうち `reference_kind` が `mark` 以外で `selection_rows` を持つものを、発信元の `selection_rows` のメソッドで行 ID の副問い合わせにし、`run_table` が `IN` 句で適用する。解決できない記述は `ignored_flow_selections` で返し、ブラウザーが選択を破棄して関連表を再取得する。

**明細表を新しい種別の選択から絞れるようにするには**（前後工程と同じ条件の種類 `flow` を再利用する場合）：(1) その種別の種別定義に `emits="flow"` と、選択記述を同じデータの行 ID の副問い合わせに変えるメソッド名 `selection_rows` を登録する。明細表の `receives` は `flow`（同じデータ）を受けるので追加は不要で、条件の組と、受け手の判定 Python の `reference_kind`・JS の `flowReceivers`／`receivedFlowSelections` は自動で導かれる。(2) ブラウザーで、その種別のイベント部品から選択記述を `setFlowSelection` 相当の発信（`flowSelections` に置き、受け手を再取得）につなぎ、選択の強調表示を用意する（`flowViews`・`highlightFlowSelection` は前後工程専用）。(3) 「同じデータに限る」の検査が種別名で書かれているので、その種別も対象に足す：`explorer_core.js` の `applyOp`（`setData`・`setType` の `type === "flow"`）、`config.py` の `flow_reference_errors`・`reference_errors` の文言の分岐。`_check_marks` は `emits_marks` で判定するので、`marks` に書けないことは自動で決まる。新しい条件の種類を作る場合は、さらに要求のキー（現行は `flow_selections` だけを読む）と JS の受け手の判定（`=== "flow"`）を足す必要がある。

**前後工程の従来方式と作業順方式の分かれ目**：データ定義の `flow_product` から `Dataset.flow_columns`（製品列・作業順列）が作られ、`_Query.sequence_columns`（`agg` が件数のときだけ `flow_columns`、それ以外は None）が方式を決める。`run_flow`（集計。作業順方式は `run_sequence_flow` で `order` の整数値の差、従来方式は行位置 `__pos` の差）・`empty_flow`（データ 0 行。作業順方式は `run_flow` を呼んで基準工程を確認し、従来方式は共通の空応答）・`selected_flow_rows`（選択記述 → 行 ID。作業順方式は `sequence_flow_rows` の `base`／`neighbors`、従来方式は範囲条件・工程・系列で `input_order`）がこれを使う。応答と選択記述の形は両方式で同じで、ブラウザーに方式の分岐は無い。

**ブラウザーの部品（#82）**：明細表は DOM 部品 `drawTable(body, c, resp, flowFiltered, emit)` を部品表 `DOM_PARTS` から引き、前後工程は `flowFigure`（Plotly）と `bindFlowEvents(getView, getSelection, hasReceivers, select)` を使う。選択記述の受け手は `explorer_core.js` の `flowReceivers`（`id` を `ref` に持ち `referenceKind` が `flow` のグラフ）と `receivedFlowSelections`（自分が受けている選択記述）が条件の組から導く。発信の経路は棒などの `emit`（`later` 経由で `apply`）と異なる。明細表の列検索・並べ替えは DOM のイベントなので `apply` を直接呼ぶ。前後工程の選択は Plotly のイベント処理の後（`setTimeout`）に `setFlowSelection` で選択記述を置き、受け手だけを再取得する（`marks` を変えないので `apply` を通らない）。

直近作業を別の行に置く場合は `gantt_sel` に ID を付け、同じデータの通常ガントを参照先に指定し、`layout` の目的の行へその ID を置く。発信元の `gantt.embedded_history` を false にするとパネル下段を閉じる。既存設定では埋め込み表示が既定。配置先のホストが DOM と上下の余白合わせを管理する。表示方法の拡張（#78）は割り当てまたは描画部品で行う。

**ポップアップ（#79）**：最上位の `popups` が、起点のグラフ ID ごとに、ダブルクリックで重ねて開くグラフの配置 `layout`（元画面の `layout` と同じ形）と、ガントの起点だけに書く `match`（列名のリスト）を持つ。起点にできるのは棒・パレート・通常ガント・直近作業ガント（`config.POPUP_ORIGIN_TYPES`）。載せたグラフが起点の条件をどう受けるかは `config.popup_receive` が決める：棒・パレートの起点はマーク（既存の値条件）、ガントの起点は、同じデータの直近作業ガントなら選択（既存の作業行）、それ以外は値の組（`match`）。`popups` にだけ載せたグラフは元画面の `layout` に無くてよい（`_check_layout` の除外）。設定の検査は `config._check_popups`（形・起点・`layout`）と `popup_match_errors`（`match` の列と型。保存時の `merge_state` でも行う）。

ポップアップのグラフは**暗黙の起点参照**で起点の条件を受ける。設定の `ref` には書かず、ブラウザーが開くときに、載せた各グラフを接頭辞 `__popup__.` を付けた ID の**複製**にする（`explorer_core.popupCharts`）。複製の要求は `popup: {origin, match?, range?}` を持ち（`popupRequest`）、サーバーの `_Query.read_popup` が複製の `ref` を書き換える：直近作業ガントは `[起点]`、他は `[起点] + 自分の ref`（自分の ref が同じポップアップのグラフなら複製の ID）。起点がガントのときは `condition_of` が、起点の選択した作業行（照合値で同じ作業と確かめたもの）の `match` の列の値を引き、種類 `tuples` の条件（値の組の OR、列どうしは AND。欠損・空文字は `IS NULL`）にする（`popup_tuples`・`tuples_condition_sql`）。起点の上流の条件も参照をたどって AND で掛かる。応答には見出し用の `popup_origin`（列と値の組）が付く。

**表示期間**：ポップアップのガントの表示期間は、要求の `popup.range` が決める。通常ガントは `gantt.range` があれば置き換え、無ければ上流の日付条件との重なりにする。直近作業ガントは表示期間に使う（`popup_period`）。ブラウザーの期間バー（開始・終了の欄、広げる・狭める・元の範囲）と、ポップアップ内のガントのズームは、同じ期間に全ガントを合わせて再取得する（`setPeriod`）。ガントの起点から開いたときの初期の期間は起点の表示範囲、棒・パレートから開いたときは各ガントの応答の範囲の両端を合わせた範囲。

**状態の分離**：複製は元のグラフと別の ID なので、DOM（`panel-`・`body-` などの ID）・要求の連番（`seq`）・`state.charts`／`state.marks`・ガントの表示状態が元画面と分かれ、ポップアップ内のクリック・ズーム・並べ替え・列検索は元画面に届かない。ポップアップ内の発信は複製の ID の枠（`state.marks["__popup__.X"]`）にだけ置かれ、受信先も複製の `ref` をたどるのでポップアップ内の複製だけになる。元画面の marks は、起点と元画面だけのグラフへの `ref` の条件を引くために読むだけで、ポップアップ内の操作からは書き込まれない。元画面の描画・参照の候補・選択の発信先は `mainIds`（元画面のグラフ）に限る。閉じると `closePopup` が複製の状態・取得中の応答・DOM を破棄し、保存はブラウザーが複製を送らず、サーバーの `merge_state` も複製を書き出さない。接頭辞 `__` はサーバー側でも予約していて、設定のグラフ ID は `__` で始められず（`config._check_charts`）、保存の marks は設定の `charts` にある ID だけを受け付ける（`_check_marks`）。次に開くと初期状態から作り直す。なお、元画面の起点の項目をダブルクリックしてポップアップを開く操作は元画面での操作なので、その項目は元画面のマークにも追加される（起点として使えるグラフだけ、単一クリックは最大 0.3 秒の保留を経て効く。`clickGate`）。

ガントの `gantt.lane_limit` を省略した場合、通常ガントは最大20レーン、直近作業ガントは全対象レーンを表示する。

### Python と JavaScript の描画（#63）

共通する色・軸・凡例の外観は Python の `common/charts` を基準とする。Data Explorer は plotly.js で描画し、作業の選択やズームのイベントを JavaScript で処理する。共通の外観を変更するときは Python 側を更新し、外観テストで JavaScript 側との一致を確認する。配布版を利用するスクリプト向けの Python API を保つ。

## 開発ツールと手法

- 実行: `uv run python scripts/<スクリプト名>.py [オプション]`
- 依存追加: `uv add <パッケージ名>`（開発専用は`uv add --dev <パッケージ名>`）
- Lint/フォーマット: `uv run ruff check .` / `uv run ruff format .`
- 型チェック: `uv run mypy .`
- テスト実行: `uv run pytest`
- ブラウザ側 JavaScript のテスト: 純粋関数は`node --test`で確かめ、pytest から
  呼び出す（Node は任意。無ければ JS のテストは skip）
- Git運用: GitFlowに従う（詳細は`docs/development-guidelines.md`のGit規約）
- ドキュメント運用: 永続的ドキュメント（`docs/`）と作業単位ドキュメント
  （`.steering/`）の使い分けは`CLAUDE.md`を参照

## 設計原則

- **モジュール化**: 各ツールは`prepare`/`process`/`analyze`/`visualize`の
  4ステップ（例外的なツールは`cli.py`/`io.py`+処理本体）に分割し、
  1モジュール・1関数の責務を絞る。
- **関心の分離**: データ加工（DuckDBのSQL）と可視化（Plotly）を分離する。
  4ステップの各関数はファイルI/Oを直接行わず、`io.py`経由でデータを
  やり取りする。
- **再利用性（汎用化・部品化）**: 保守性と拡張性を高く保つため、できる限り
  汎用化し、継承による部品化を行う。複数ツールに共通する処理・構造は
  `src/analyse_tool/common/`の共通関数や基底クラスに切り出し、各ツールは
  それを継承・利用して差分だけを実装する。
  - 重複なく（同じ処理を2か所に書かない）、漏れなく（基底クラスで決めた
    手順を各ツールが欠かさず実装する）作る。
  - 例外: 汎用化・継承によって大きな性能低下が生じる場合（例: 数億行規模の
    集計で、汎用化のために pandas への全件ロードや SQL の分割実行が必要に
    なる場合）は、汎用化しなくてよい。その場合は理由をコードのコメントに残す。
- **依存の方向**: `common/`配下は各ツールのサブパッケージに依存しない
  一方向の関係を保つ。プロジェクト単位の中間層`<プロジェクト名>/common/`
  も同様に、そのプロジェクト内の各ツールのサブパッケージに依存しない。
  ツール間（例:`customer_pref_summary`と`generate_sample_data`）の
  相互依存も禁止する。

具体的なモジュール分割・依存関係の設計は`docs/functional-design.md`の
「コンポーネント設計」に記載し、フォルダ構成への反映は
`docs/repository-structure.md`に記載する。

## 技術的制約と要件

- **実行環境**: ローカルPCでの単一ユーザー実行を前提とし、サーバーの
  常時稼働は行わない。対話型の探索ツールは、実行中だけ`127.0.0.1`の
  ローカルサーバーを起動する（終了時に止める）。
- **Pythonバージョン**: `.python-version`（現在`3.10`）、
  `pyproject.toml`の`requires-python = ">=3.10"`に準拠する。
- **ブラウザ**: 可視化レポートは`file://`で直接開けるモダンブラウザ
  （Chrome/Edge/Firefox等）を前提とし、WebGL（`scattergl`）が有効で
  あることを前提とする。対話型の探索ツールの画面は、ローカルサーバーの
  URL（`http://127.0.0.1:<port>/`）で開く。
- **パッケージング**: `src/analyse_tool/__init__.py`が存在しない間は
  `pyproject.toml`の`[tool.uv] package = false`により、自身を
  ビルド対象パッケージとして扱わない。`src/`を本採用したらこの設定を
  見直す。
- **将来のdbt導入を見据えたSQLの書き方**: 将来`dbt`を導入する際に大きな
  構成変更が要らないよう、DuckDB SQLの書き方を今のうちから統一しておく
  （具体的な規約は`docs/development-guidelines.md`の「SQLの書き方」を
  参照。移行手順・対応表は導入時に作成する）。
- **ロギング**: 現状は`print()`による標準出力のみを方針とする（詳細な
  規約は`docs/development-guidelines.md`を参照）。
- **依存バージョン・DuckDB互換性**: `uv.lock`はコミットして固定し、依存の
  更新は`uv add`/`uv sync`経由で行う。特にDuckDBはバージョン間でSQL挙動
  が変わりうるため、バージョンを上げる際は主要ツールの動作確認をしてから
  `uv.lock`を更新する。
- **エラーハンドリング・出力の安全性**: 出力ファイルは既存ファイルを
  上書きする方針だが、大量データ生成中の異常終了で壊れた（中途半端な）
  ファイルが残るリスクがある（具体的な安全な書き込み方の規約は
  `docs/development-guidelines.md`を参照）。

## パフォーマンス要件

- 数百万〜数億行規模のデータでも、`prepare`/`process`がpandasへ全件
  ロードせず、DuckDBのSQL集計で完結すること。
- `generate_sample_data`は`CHUNK_ROWS`（既定100万行）単位でParquetを
  追記書き出しし、メモリ使用量を一定に保つ。
- 大量点が必要な散布図は`scattergl`（WebGL）を既定にし、描画点数が
  数万点程度を超える場合は間引き・ビニング集計を検討する。
- 複数グラフを1つのHTMLにまとめる際は`include_plotlyjs="cdn"`を使い、
  plotly.js本体を毎回埋め込まない。
  ローカルサーバーを持つツールは、`plotly`パッケージに同梱の plotly.js を
  サーバーから配信してよい（ネットワークにつながらない環境でも動かすため）。
