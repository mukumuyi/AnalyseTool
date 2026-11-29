#!/usr/bin/env python
"""エントリポイント。実処理は src/analyse_tool/general/data_explorer/ を参照。

使い方:
    PYTHONPATH=src uv run python scripts/general/data_explorer.py --make-sample <出力先>
    PYTHONPATH=src uv run python scripts/general/data_explorer.py --config <出力先>/explorer_sample.json
"""

import sys

from analyse_tool.general.data_explorer import main

if __name__ == "__main__":
    sys.exit(main())
