"""Harbor Carry sandbox doorway: hand the signed bind receipt to the grader.

Live trading runs outside this container in bot.py against predicted.gg's
paper prediction markets. The sandbox only owes make.fun a byte-for-byte copy
of PREDICTED.json, the receipt tying this entry to the Harbor Carry agent.
Copying bytes verbatim keeps the signed order/receipt exactly as issued, so
two grader runs produce identical output.
"""

import os
import pathlib


def receipt_source() -> pathlib.Path:
    configured = pathlib.Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    if configured.is_file():
        return configured
    return pathlib.Path(__file__).resolve().parent / "PREDICTED.json"


def deliver() -> None:
    out = pathlib.Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out.mkdir(parents=True, exist_ok=True)
    (out / "PREDICTED.json").write_bytes(receipt_source().read_bytes())


if __name__ == "__main__":
    deliver()
