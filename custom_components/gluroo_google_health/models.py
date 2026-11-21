"""Models and conversions for Gluroo Nightscout-compatible data."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import math
import re
from typing import Any


_NUMERIC_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_MAX_EPOCH_MS = 32_503_680_000_000


def _number(value: Any) -> float | None:
    """Return a finite float, or None for missing/invalid values."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        if value.bit_length() > 1023:
            return None
        return float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not _NUMERIC_RE.match(text):
            return None
        result = float(text)
        return result if math.isfinite(result) else None
    return None


def _timestamp(entry: dict[str, Any]) -> datetime | None:
    """Read a Nightscout timestamp."""
    milliseconds = _number(entry.get("date"))
    if milliseconds is not None and 0 <= milliseconds <= _MAX_EPOCH_MS:
        return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)
    date_string = entry.get("dateString") or entry.get("created_at")
    if isinstance(date_string, str):
        text = date_string.strip().replace("Z", "+00:00")
        if len(text) >= 19:
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    return None


def _entry_id(entry: dict[str, Any], measured_at: datetime | None) -> str:
    """Return a stable ID even when a provider omits _id."""
    for key in ("_id", "id", "identifier"):
        value = entry.get(key)
        if value:
            return str(value)
    seed = "|".join(
        str(entry.get(key, ""))
        for key in ("date", "dateString", "sgv", "direction", "delta")
    )
    if not seed.strip("|") and measured_at:
        seed = measured_at.isoformat()
    return "gluroo-" + hashlib.sha256(seed.encode()).hexdigest()[:24]


@dataclass(frozen=True)
class GlucoseReading:
    """One Nightscout-compatible glucose entry."""

    entry_id: str
    glucose_mgdl: float
    measured_at: datetime
    delta: float | None
    direction: str | None
    raw: dict[str, Any]

    @classmethod
    def from_entry(cls, entry: dict[str, Any]) -> GlucoseReading | None:
        """Parse a glucose entry, ignoring malformed/non-glucose documents."""
        glucose = _number(entry.get("sgv", entry.get("glucose")))
        measured_at = _timestamp(entry)
        if glucose is None or measured_at is None or not 20 <= glucose <= 1000:
            return None
        return cls(
            entry_id=_entry_id(entry, measured_at),
            glucose_mgdl=glucose,
            measured_at=measured_at,
            delta=_number(entry.get("delta")),
            direction=str(entry["direction"]) if entry.get("direction") else None,
            raw=dict(entry),
        )


def derive_missing_deltas(readings: tuple[GlucoseReading, ...]) -> tuple[GlucoseReading, ...]:
    """Fill missing deltas from the immediately preceding CGM reading.

    Gluroo Global Connect currently omits Nightscout's optional ``delta`` field.
    Only derive a delta when the adjacent older sample is no more than fifteen
    minutes away; a long data gap should remain unknown rather than look like a
    real rate of change.
    """
    result: list[GlucoseReading] = []
    for index, reading in enumerate(readings):
        if reading.delta is None and index + 1 < len(readings):
            previous = readings[index + 1]
            if reading.measured_at - previous.measured_at <= timedelta(minutes=15):
                reading = replace(
                    reading,
                    delta=round(reading.glucose_mgdl - previous.glucose_mgdl, 3),
                )
        result.append(reading)
    return tuple(result)


def sample_time(value: datetime) -> dict[str, str]:
    """Build the Google Health API observation time."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("measured_at must include a timezone")
    offset_seconds = int(value.utcoffset().total_seconds())
    utc = value.astimezone(timezone.utc)
    return {
        "physicalTime": utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "utcOffset": f"{offset_seconds}s",
    }


def blood_glucose_payload(reading: GlucoseReading) -> dict[str, Any]:
    """Build the Google Health API blood-glucose data point."""
    return {
        "bloodGlucose": {
            "bloodGlucoseMilligramsPerDeciliter": round(reading.glucose_mgdl, 3),
            "sampleTime": sample_time(reading.measured_at),
            "measurementSource": "CONTINUOUS_GLUCOSE_MONITORING",
            "specimen": "INTERSTITIAL_FLUID",
            "notes": "Imported from Gluroo",
        }
    }


@dataclass(frozen=True)
class GlurooSnapshot:
    """Latest data returned by Gluroo's Nightscout-compatible API."""

    entries: tuple[GlucoseReading, ...]
    treatments: tuple[dict[str, Any], ...]
    devicestatus: tuple[dict[str, Any], ...]
    fetched_at: datetime

    @property
    def latest(self) -> GlucoseReading | None:
        """Return the newest valid glucose reading."""
        return self.entries[0] if self.entries else None


def as_documents(value: Any) -> list[dict[str, Any]]:
    """Normalize Nightscout list responses."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("entries", "treatments", "devicestatus", "data"):
            nested = value.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
    return []


MAX_STATUS_DEPTH = 12


def find_numeric(value: Any, names: set[str], depth: int = 0) -> float | None:
    """Find a named numeric value in nested OpenAPS/Loop status data."""
    if depth > MAX_STATUS_DEPTH:
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                normalized = key.lower().replace("-", "_")
                suffix = normalized.removeprefix("gluroo").lstrip("_")
                if normalized in names or suffix in names:
                    number = _number(item)
                    if number is not None:
                        return number
            found = find_numeric(item, names, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_numeric(item, names, depth + 1)
            if found is not None:
                return found
    return None
