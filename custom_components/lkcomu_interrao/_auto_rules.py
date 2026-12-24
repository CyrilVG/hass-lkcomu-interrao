"""Pure safety rules and durable once-per-period claims for managed submission."""
from datetime import date, time
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import tempfile


class SubmissionBlocked(ValueError):
    """A stable reason code that must never cause a POST."""


def parse_reading(value):
    if value is None or isinstance(value, bool):
        raise SubmissionBlocked("invalid_reading")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SubmissionBlocked("invalid_reading") from exc
    if not math.isfinite(result) or result < 0:
        raise SubmissionBlocked("invalid_reading")
    return result


def due(now, day, at):
    """Catch up after the chosen day/time, but never before them."""
    try:
        day = int(day)
        at = time.fromisoformat(at)
        if not 1 <= day <= 28 or at.tzinfo is not None:
            return False
    except (TypeError, ValueError):
        return False
    return now.day >= day and now.time() >= at


def validate_period(start, end, today, last_date):
    if (
        not isinstance(start, date) or not isinstance(end, date)
        or start > end or not start <= today <= end
    ):
        raise SubmissionBlocked("outside_period")
    if not isinstance(last_date, date) or last_date > today:
        raise SubmissionBlocked("missing_previous_date")
    if start <= last_date <= end:
        raise SubmissionBlocked("already_submitted")


def prepare_readings(raw, references):
    """All zones, no inferred zero, no regression, no identical submission."""
    if not raw or set(raw) != set(references):
        raise SubmissionBlocked("zone_mismatch")
    result = {}
    changed = False
    for zone, raw_value in raw.items():
        last, current = references[zone]
        # A previous reading is mandatory. Some legacy adapters substitute
        # zero for an unknown reading; a real first reading needs manual review.
        baseline = parse_reading(last)
        if baseline == 0:
            raise SubmissionBlocked("missing_previous_reading")
        if current is not None:
            baseline = max(baseline, parse_reading(current))
        value = math.floor(parse_reading(raw_value))
        if value < baseline:
            raise SubmissionBlocked("reading_decreased")
        changed |= value > baseline
        result[zone] = value
    if not changed:
        raise SubmissionBlocked("unchanged")
    return result


def period_key(entry_id, meter_id, start, end):
    # One claim per billing month, even if the provider adjusts the end date.
    # Do not let removing and re-adding the same config entry defeat the guard.
    return sha256(f"{meter_id}|{start:%Y-%m}".encode()).hexdigest()


class AttemptJournal:
    """Exclusive on-disk attempt marker, written before any POST.

    Even a truncated/corrupt marker blocks a repeat. Files are local to HA.
    Atomic creation prevents a duplicate between callers and across restart.
    """

    def __init__(self, path):
        self.root = Path(path)

    def exists(self, key):
        return (self.root / (key + ".json")).exists()

    def read(self, key):
        """Read a marker without ever creating or modifying a claim."""
        try:
            with (self.root / (key + ".json")).open(encoding="utf-8") as file:
                record = json.load(file)
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"status": "uncertain", "reason": "journal_invalid"}
        if not isinstance(record, dict) or record.get("status") not in {
            "attempted", "uncertain", "accepted", "confirmed",
        }:
            return {"status": "uncertain", "reason": "journal_invalid"}
        return record

    @staticmethod
    def _sync_directory(path):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def claim(self, key, record):
        self.root.mkdir(parents=True, exist_ok=True)
        self._sync_directory(self.root.parent)
        path = self.root / (key + ".json")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(record, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        self._sync_directory(self.root)
        return True

    def update(self, key, record):
        path = self.root / (key + ".json")
        # Never create a new marker here or remove the original on failure.
        if not path.is_file():
            raise OSError("Attempt marker missing")
        fd, tmp = tempfile.mkstemp(prefix=".update-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(record, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
            self._sync_directory(self.root)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
