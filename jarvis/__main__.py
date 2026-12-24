"""Entry points for `python -m jarvis.ui.app` and `python -m jarvis.engine.daemon`."""
from __future__ import annotations

import sys


def ui_main() -> None:
    from .ui.app import main

    sys.exit(main())


def engine_main() -> None:
    from .engine.daemon import main

    sys.exit(main())


if __name__ == "__main__":
    print("Use: python -m jarvis.ui.app  OR  python -m jarvis.engine.daemon", file=sys.stderr)
    sys.exit(1)
