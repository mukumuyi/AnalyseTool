"""data_explorer の引数定義。"""

from __future__ import annotations

import argparse

DEFAULT_PORT = 8765


def _port(text: str) -> int:
    try:
        value = int(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            f"ポートは 1〜65535 の整数で指定してください: {text}"
        ) from e
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(
            f"ポートは 1〜65535 の整数で指定してください: {text}"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="data_explorer",
        description=(
            "設定ファイル（JSON）のデータ・計算列・グラフ構成を読み込み、"
            "グラフの軸やデータを切り替えながらマーキング連動で探索できる画面を、"
            "ローカルサーバー（127.0.0.1）で開く。"
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--config", help="設定ファイル（JSON）のパス。")
    target.add_argument(
        "--make-sample",
        metavar="出力先",
        help=(
            "作り物の Web アクセスログ（Parquet 2つ）と、それを読む設定 JSON を出力先に書いて終了する"
            "（サーバーは起動しない）。"
        ),
    )
    parser.add_argument(
        "--port",
        type=_port,
        default=None,
        help=f"待ち受けるポート（1〜65535、既定: {DEFAULT_PORT}）。--make-sample とは併用できない。",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """引数を読む。`--make-sample` と `--port` の併用は引数の誤り（終了コード2）にする。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.make_sample is not None and args.port is not None:
        parser.error("--make-sample と --port は併用できません")
    if args.port is None:
        args.port = DEFAULT_PORT
    return args
