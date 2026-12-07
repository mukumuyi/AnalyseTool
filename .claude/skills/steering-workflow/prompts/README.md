# サブエージェントに渡す指示文

`docs/development-process.md` の要件の独立確認・受け入れテスト作成・独立レビュー①〜③で、
作業セッションが Agent ツール（`subagent_type: general-purpose`）を起動するときに使う。

使い方：該当ファイルの本文を読み、`{{...}}` を実際のパス等に置き換えて、そのまま prompt に渡す。
**指示文と成果物のパス以外（経緯の説明・会話の要約・「たぶん大丈夫」等の見立て）は足さない。**
簡易コースでは requirements.md・design.md の代わりに tasklist.md のパスを渡す（`test-writer.md`・`impl-review.md` の「簡易コースのとき」を参照）。

| ファイル | 使う場面 |
| --- | --- |
| `requirements-check.md` | 要件の独立確認（承認①の前） |
| `design-review.md` | 独立レビュー①（design.md 完成時） |
| `tasklist-review.md` | 独立レビュー②（tasklist.md 完成時） |
| `test-writer.md` | 受け入れテストの作成（実装の前）、テストの修正依頼 |
| `impl-review.md` | 独立レビュー③（実装・テスト完了時） |

作業者は正本の「モデルと推論強度の選定」に従い、必要能力と実行面に合う独立文脈を用意する。簡易コースで起動する役割はテスト作成と独立③。通常の要求確認・①・②は起動しない。各役の成果は該当工程の文書に記録し、次工程には結果と対象版を渡す。
