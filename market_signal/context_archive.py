"""Local records of what the observation service actually returned at capture time."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


ARCHIVE_ROOT = Path(__file__).resolve().parents[1] / "data" / "runs"


def save_context(report: dict, root: Path = ARCHIVE_ROOT) -> Path:
    if report.get("mode") != "live":
        raise ValueError("Only a live observation can create a capture")
    observed = datetime.fromisoformat(report["as_of"])
    if observed.utcoffset() is None:
        raise ValueError("Capture requires an observation time with timezone")
    folder = root / date.fromisoformat(report["market_date"]).isoformat() / "captures"
    folder.mkdir(parents=True, exist_ok=True)
    captured = {**report, "mode": "historical_replay"}
    raw = (json.dumps(captured, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    stamp = observed.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"{stamp}_{digest}.json"
    temporary = NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False)
    try:
        with temporary:
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
        # Readers see a complete file; repeated captures of identical data share it.
        try:
            os.link(temporary.name, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError("Existing capture differs from its recorded hash")
    finally:
        Path(temporary.name).unlink(missing_ok=True)
    return path


def read_context_capture(path: Path) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != path.stem.rsplit("_", 1)[-1]:
        raise ValueError("Capture checksum mismatch")
    report = json.loads(raw)
    if report.get("mode") != "historical_replay":
        raise ValueError("Expected an archived observation")
    return report
