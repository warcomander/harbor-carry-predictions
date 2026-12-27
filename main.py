"""Harbor Carry doorway for the sandbox grader (revised handoff).

Trading itself lives in bot.py, running live against predicted.gg paper
prediction markets. Inside this container the only obligation is handing
make.fun an untouched copy of PREDICTED.json: that receipt binds this
entry to the Harbor Carry agent, and copying its bytes verbatim keeps
the signed order exactly as issued, so repeat grader runs agree.
"""

import os
import pathlib


def locate_receipt() -> pathlib.Path:
    """Prefer the mounted bot directory, else the copy beside this file."""
    mounted = pathlib.Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    if mounted.is_file():
        return mounted
    return pathlib.Path(__file__).resolve().parent / "PREDICTED.json"


def hand_over_receipt() -> None:
    """Write the receipt bytes, unmodified, into the grader output dir."""
    destination_dir = pathlib.Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    destination_dir.mkdir(parents=True, exist_ok=True)
    receipt_bytes = locate_receipt().read_bytes()
    (destination_dir / "PREDICTED.json").write_bytes(receipt_bytes)


if __name__ == "__main__":
    hand_over_receipt()
