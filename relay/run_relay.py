#!/usr/bin/env python3
"""Discord Voice Relay 起動スクリプト (Windows / Termux 共通)。

  python run_relay.py              # config.json で起動
  python run_relay.py --check      # 設定・依存の確認
  python run_relay.py --self-test  # オフライン自己診断
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from relay.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
