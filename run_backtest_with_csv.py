from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any, Callable, List

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import sr_strategy.backtest as bt  # noqa: E402
from sr_strategy.futures_csv_loader import load_futures_csv  # noqa: E402


def _extract_cli_csv_and_strip_argv(argv: List[str]) -> tuple[str, bool, List[str]]:
    fut_csv = ""
    assume_utc = False
    cleaned: List[str] = [argv[0]]
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--fut-csv" and i + 1 < len(argv):
            fut_csv = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--fut-csv="):
            fut_csv = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--assume-utc-if-naive":
            assume_utc = True
        cleaned.append(arg)
        i += 1
    return fut_csv, assume_utc, cleaned


def _wrap_attach_futures(orig_attach: Callable[..., Any], csv_bars: List[Any]) -> Callable[..., Any]:
    sig = inspect.signature(orig_attach)
    params = list(sig.parameters.keys())
    fut_idx = 0
    for idx, name in enumerate(params):
        if "fut" in name.lower():
            fut_idx = idx
            break

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        args_list = list(args)
        if fut_idx < len(args_list):
            if not args_list[fut_idx]:
                args_list[fut_idx] = csv_bars
        else:
            fut_kw = params[fut_idx] if fut_idx < len(params) else "fut_bars"
            if not kwargs.get(fut_kw):
                kwargs[fut_kw] = csv_bars
        return orig_attach(*args_list, **kwargs)

    return _wrapped


def _patch_backtest_for_csv(csv_bars: List[Any]) -> None:
    if hasattr(bt, "fetch_upstox_futures_candles_v3"):
        bt.fetch_upstox_futures_candles_v3 = lambda *args, **kwargs: []  # type: ignore[assignment]
    if hasattr(bt, "fetch_upstox_expired_futures_candles_v2"):
        bt.fetch_upstox_expired_futures_candles_v2 = lambda *args, **kwargs: []  # type: ignore[assignment]

    if hasattr(bt, "attach_futures_volume_and_rvol"):
        orig_attach = bt.attach_futures_volume_and_rvol
        bt.attach_futures_volume_and_rvol = _wrap_attach_futures(orig_attach, csv_bars)  # type: ignore[assignment]


def main() -> None:
    fut_csv, assume_utc, cleaned_argv = _extract_cli_csv_and_strip_argv(sys.argv)
    if fut_csv:
        csv_bars = load_futures_csv(fut_csv, assume_utc_if_naive=assume_utc)
        print(f"[INFO] Loaded {len(csv_bars)} futures CSV bars from {fut_csv}")
        _patch_backtest_for_csv(csv_bars)

    sys.argv = cleaned_argv
    bt.main()


if __name__ == "__main__":
    main()