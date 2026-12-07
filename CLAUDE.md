# CLAUDE.md（プロジェクトメモリ）

## 概要
開発を進めるうえで遵守すべき標準ルールを定義します。

## プロジェクト構造
本リポジトリは、データ分析ツール専用のリポジトリです。

## ドキュメントの分類

### 1. 永続的ドキュメント（`docs/`）
アプリケーション全体の「何を作るか」「どう作るか」を定義する恒久的なドキュメント。
基本設計や方針が変わらない限り更新しません。プロジェクト全体の「北極星」として機能します。

| ファイル | 役割 |
| --- | --- |
| `docs/product-requirements.md` | プロダクト要求定義書 |
| `docs/functional-design.md` | 機能設計書 |
| `docs/architecture.md` | 技術仕様書 |
| `docs/repository-structure.md` | リポジトリ構造定義書 |
| `docs/development-guidelines.md` | 開発ガイドライン |
| `docs/diagram-guidelines.md` | 図表・ダイアグラムガイドライン |
| `docs/glossary/` | ユビキタス言語定義（`common.md`＝横断用語、`<プロジェクト名>.md`＝プロジェクト固有用語） |

各ファイルに何を書くかは、そのファイル冒頭の見出し構成に従います。

### 2. 作業単位ドキュメント（`.steering/`）
特定の開発作業における「今回何をするか」を定義する一時的なドキュメント。
作業ごとに新しいディレクトリを作成し、完了後は履歴として保持します。

```
.steering/[YYYYMMDD]-[開発タイトル]/
├── requirements.md   # 今回の作業の要求内容
├── design.md         # 変更内容の設計
└── tasklist.md       # タスクリストと進捗
```

例: `.steering/20250115-add-tag-feature/`

命名規則・作成手順の詳細は `docs/development-process.md` を参照。

## 開発の進め方

- 機能追加・修正時: `steering-workflow` skill（`.claude/skills/steering-workflow/`）に従う
  （`docs/development-process.md` の「共通ルール」「工程間の引き継ぎ」と、通常・簡易の該当工程を参照）
- 依頼が一文で言い切れないとき・可視化を含むとき: `/kabeuchi`（壁打ち）で要件を固める
- 図表・ダイアグラムを書く際: `docs/diagram-guidelines.md` を参照

初回セットアップ時の手順は、新規プロジェクトを始める際のテンプレートとして
`docs/development-process.md` にのみ残す（本リポジトリは初回セットアップ済みのため
ここでは参照しない）。

## 注意事項

- 回答は簡潔に（結論を先に、冗長な説明を避ける）
- 作業単位ドキュメントは1ファイルずつ作成する。通常コースでは、人間の承認は requirements.md
  （可視化を含む場合は design.md も）で**必ず得てから次に進む**。簡易コース
  （`docs/development-process.md` の「簡易コース」）では、requirements.md・design.md を作らず、
  tasklist.md の判定と受け入れ条件で承認を1回得てから次に進む。それ以外のファイル・実装は、
  サブエージェントによる独立レビューを経て自動で進める（`docs/development-process.md`）
- 永続的ドキュメント（`docs/`）の新規作成・方針変更は、1ファイルごとに確認・承認を得る
- 永続的ドキュメントと作業単位ドキュメントを混同しない
- `.steering/` のディレクトリ名は日付と開発タイトルで明確に識別できるようにする
- コーディング規約・スタイリング規約・テスト規約・Git規約の詳細は `docs/development-guidelines.md` を参照
