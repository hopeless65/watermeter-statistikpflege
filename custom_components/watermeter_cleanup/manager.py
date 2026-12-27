"""Statistics scanning and correction manager for a monotonic water meter."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import DEFAULT_DATABASE_PATH, DOMAIN, SIGNAL_UPDATE

VERIFY_TIMEOUT_SECONDS = 120
VERIFY_TOLERANCE_NATIVE = 0.00001

BACKUP_RETENTION_COUNT = 5

# Water-meter specific detection rules.
# A negative change in the absolute meter reading is physically impossible.
# The pairing window allows for a matching positive jump shortly before or
# after a negative jump (for example while the optical reader is being moved).
STATE_NEGATIVE_EPSILON_LITERS = 0.05
PAIR_WINDOW_MINUTES = 180
PAIR_RELATIVE_TOLERANCE = 0.05
# Minimum match tolerance is deliberately small. A 1 L floor caused e.g.
# -0.7 L and +0.1 L to be paired even though the second interval did not
# compensate the first and could be genuine consumption.
PAIR_ABSOLUTE_TOLERANCE_LITERS = 0.05
# A meter replacement/reset is recognized when the negative absolute-state
# jump is followed by a positive Recorder sum increase matching the new
# absolute meter reading. This is diagnostic only and never authorizes a fix.
RESET_MATCH_ABSOLUTE_TOLERANCE_LITERS = 2.0
RESET_MATCH_RELATIVE_TOLERANCE = 0.02
EVENT_CLUSTER_GAP_MINUTES = 30
SUM_ZERO_EPSILON_LITERS = 0.05
SUM_NEGATIVE_EPSILON_LITERS = 0.05


@dataclass(frozen=True)
class StatisticPoint:
    """One statistics row, with changes from the previous interval."""

    table: str
    table_label: str
    row_id: int
    start_ts: float
    interval_seconds: float | None
    current_state_liters: float | None
    delta_state_liters: float | None
    delta_sum_native: float | None
    delta_sum_liters: float | None

    @property
    def key(self) -> tuple[str, int]:
        return (self.table, self.row_id)


@dataclass(frozen=True)
class Candidate:
    """One interval whose running sum should be adjusted to zero change."""

    table: str
    table_label: str
    row_id: int
    start_ts: float
    delta_native: float
    delta_liters: float
    delta_state_liters: float | None
    reason: str
    paired_timestamp: float | None = None
    event_id: str | None = None
    event_kind: str | None = None

    @property
    def adjustment_native(self) -> float:
        # Home Assistant adds this offset to sum at this timestamp and later.
        return -self.delta_native

    @property
    def adjustment_liters(self) -> float:
        return -self.delta_liters

    def as_dict(self, timezone_name: str) -> dict[str, Any]:
        """Return a frontend-friendly representation."""
        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = datetime.now().astimezone().tzinfo
        when = datetime.fromtimestamp(self.start_ts, tz=tz)
        paired = (
            datetime.fromtimestamp(self.paired_timestamp, tz=tz).strftime("%d.%m.%Y %H:%M:%S %z")
            if self.paired_timestamp is not None
            else None
        )
        return {
            "resolution": self.table_label,
            "timestamp": when.strftime("%d.%m.%Y %H:%M:%S %z"),
            # delta_liters is the change in the statistical running sum.
            "delta_liters": round(self.delta_liters, 1),
            "delta_sum_liters": round(self.delta_liters, 1),
            "delta_state_liters": (
                round(self.delta_state_liters, 1)
                if self.delta_state_liters is not None
                else None
            ),
            "correction_liters": round(self.adjustment_liters, 1),
            "row_id": self.row_id,
            "epoch": self.start_ts,
            "reason": self.reason,
            "paired_timestamp": paired,
            "event_id": self.event_id,
            "event_kind": self.event_kind,
        }


@dataclass(frozen=True)
class ScanEvent:
    """Related correction intervals grouped into one physical anomaly event."""

    event_id: str
    kind: str
    start_ts: float
    end_ts: float
    candidates: tuple[Candidate, ...]

    def as_dict(self, timezone_name: str) -> dict[str, Any]:
        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            tz = datetime.now().astimezone().tzinfo
        start = datetime.fromtimestamp(self.start_ts, tz=tz)
        end = datetime.fromtimestamp(self.end_ts, tz=tz)
        rows = [candidate.as_dict(timezone_name) for candidate in self.candidates]
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "start": start.strftime("%d.%m.%Y %H:%M:%S %z"),
            "end": end.strftime("%d.%m.%Y %H:%M:%S %z"),
            "interval_count": len(rows),
            "correction_count": len(rows),
            "rows": rows,
        }


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    """Open SQLite in read-only mode."""
    if not db_path.is_file():
        raise RuntimeError(f"Datenbank nicht gefunden: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _get_metadata(connection: sqlite3.Connection, statistic_id: str) -> tuple[int, str]:
    row = connection.execute(
        "SELECT id, source, unit_of_measurement, has_sum FROM statistics_meta WHERE statistic_id=?",
        (statistic_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Statistik {statistic_id!r} wurde nicht gefunden.")
    if row["source"] != "recorder" or not row["has_sum"]:
        raise RuntimeError("Die Statistik ist keine Recorder-Summenstatistik.")
    unit = row["unit_of_measurement"]
    if unit not in ("m³", "m3", "L", "l"):
        raise RuntimeError(f"Nicht unterstützte Einheit: {unit!r}")
    return int(row["id"]), str(unit)


def _read_points(
    connection: sqlite3.Connection,
    table: str,
    metadata_id: int,
    liters_per_unit: float,
    max_start_ts: float | None = None,
    initial_previous_state: float | None = None,
    initial_previous_sum: float | None = None,
    initial_previous_ts: float | None = None,
) -> list[StatisticPoint]:
    """Read state/sum deltas from one non-overlapping statistics range."""
    if table not in ("statistics", "statistics_short_term"):
        raise ValueError("Ungültige Statistiktabelle")

    rows = connection.execute(
        f"SELECT id, start_ts, state, sum FROM {table} "
        "WHERE metadata_id=? ORDER BY start_ts",
        (metadata_id,),
    )
    previous_state = initial_previous_state
    previous_sum = initial_previous_sum
    previous_ts = initial_previous_ts
    label = "Stunde" if table == "statistics" else "5 Minuten"
    points: list[StatisticPoint] = []

    for row in rows:
        timestamp = float(row["start_ts"])
        if max_start_ts is not None and timestamp >= max_start_ts:
            break

        current_state = float(row["state"]) if row["state"] is not None else None
        current_sum = float(row["sum"]) if row["sum"] is not None else None
        interval_seconds = (
            timestamp - previous_ts
            if previous_ts is not None and timestamp > previous_ts
            else None
        )

        delta_state_liters = None
        if current_state is not None and previous_state is not None:
            delta_state_liters = (current_state - previous_state) * liters_per_unit

        delta_sum_native = None
        delta_sum_liters = None
        if current_sum is not None and previous_sum is not None:
            delta_sum_native = current_sum - previous_sum
            delta_sum_liters = delta_sum_native * liters_per_unit

        points.append(
            StatisticPoint(
                table=table,
                table_label=label,
                row_id=int(row["id"]),
                start_ts=timestamp,
                interval_seconds=interval_seconds,
                current_state_liters=(
                    current_state * liters_per_unit if current_state is not None else None
                ),
                delta_state_liters=delta_state_liters,
                delta_sum_native=delta_sum_native,
                delta_sum_liters=delta_sum_liters,
            )
        )

        # Keep state, sum and time baselines aligned. If an incomplete row
        # occurs, the next comparison spans the full gap and the flow limit
        # is scaled conservatively instead of comparing unlike intervals.
        if current_state is not None and current_sum is not None:
            previous_state = current_state
            previous_sum = current_sum
            previous_ts = timestamp

    return points


def _pair_jumps(
    points: list[StatisticPoint],
    *,
    value_field: str,
    epsilon_liters: float,
) -> tuple[dict[tuple[str, int], StatisticPoint], int]:
    """Pair negative jumps with similarly sized positive jumps nearby.

    The field is either ``delta_state_liters`` (absolute meter reading) or
    ``delta_sum_liters`` (Recorder's running consumption sum). Each positive
    interval can be paired only once per field.
    """
    if value_field not in ("delta_state_liters", "delta_sum_liters"):
        raise ValueError("Ungültiges Sprungfeld")

    negatives = [
        point for point in points
        if getattr(point, value_field) is not None
        and getattr(point, value_field) < -epsilon_liters
    ]
    positives = [
        point for point in points
        if getattr(point, value_field) is not None
        and getattr(point, value_field) > epsilon_liters
    ]

    used_positive: set[tuple[str, int]] = set()
    paired: dict[tuple[str, int], StatisticPoint] = {}
    window_seconds = PAIR_WINDOW_MINUTES * 60

    for negative in sorted(negatives, key=lambda item: item.start_ts):
        negative_size = abs(float(getattr(negative, value_field)))
        allowed_difference = max(
            PAIR_ABSOLUTE_TOLERANCE_LITERS,
            negative_size * PAIR_RELATIVE_TOLERANCE,
        )
        possible: list[tuple[float, float, StatisticPoint]] = []
        for positive in positives:
            if positive.key in used_positive:
                continue
            time_distance = abs(positive.start_ts - negative.start_ts)
            if time_distance > window_seconds:
                continue
            # Never pair an hourly bucket with a five-minute bucket. They
            # represent different resolutions and may describe different
            # sampling windows.
            if positive.table != negative.table:
                continue
            positive_size = float(getattr(positive, value_field))
            size_difference = abs(negative_size - positive_size)
            if size_difference <= allowed_difference + 1e-6:
                possible.append((time_distance, size_difference, positive))

        if possible:
            _, _, match = min(possible, key=lambda item: (item[0], item[1]))
            paired[negative.key] = match
            used_positive.add(match.key)

    return paired, len(negatives)


def _pair_sum_jumps_with_state_validation(
    points: list[StatisticPoint],
) -> tuple[dict[tuple[str, int], StatisticPoint], int]:
    """Pair sum rebounds only when the absolute meter state confirms them.

    A positive consumption delta can be genuine use (for example a leak or
    high water demand). It is therefore not sufficient that a positive sum
    happens to be close in size and time to a negative sum. Both endpoints
    must also show opposite, similarly sized absolute meter-state movements.
    This deliberately favours false negatives over deleting real consumption.
    """
    total_negative_sum_drops = sum(
        1 for point in points
        if point.delta_sum_liters is not None
        and point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS
    )
    negatives = [
        point for point in points
        if point.delta_sum_liters is not None
        and point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS
        and point.delta_state_liters is not None
        and point.delta_state_liters < -STATE_NEGATIVE_EPSILON_LITERS
    ]
    positives = [
        point for point in points
        if point.delta_sum_liters is not None
        and point.delta_sum_liters > SUM_NEGATIVE_EPSILON_LITERS
        and point.delta_state_liters is not None
        and point.delta_state_liters > STATE_NEGATIVE_EPSILON_LITERS
    ]

    used_positive: set[tuple[str, int]] = set()
    paired: dict[tuple[str, int], StatisticPoint] = {}
    window_seconds = PAIR_WINDOW_MINUTES * 60

    for negative in sorted(negatives, key=lambda item: item.start_ts):
        negative_sum_size = abs(float(negative.delta_sum_liters))
        negative_state_size = abs(float(negative.delta_state_liters))
        sum_tolerance = max(
            PAIR_ABSOLUTE_TOLERANCE_LITERS,
            negative_sum_size * PAIR_RELATIVE_TOLERANCE,
        )
        state_tolerance = max(
            PAIR_ABSOLUTE_TOLERANCE_LITERS,
            negative_state_size * PAIR_RELATIVE_TOLERANCE,
        )
        possible: list[tuple[float, float, float, StatisticPoint]] = []
        for positive in positives:
            if positive.key in used_positive or positive.table != negative.table:
                continue
            time_distance = abs(positive.start_ts - negative.start_ts)
            if time_distance > window_seconds:
                continue
            positive_sum_size = float(positive.delta_sum_liters)
            positive_state_size = float(positive.delta_state_liters)
            sum_difference = abs(negative_sum_size - positive_sum_size)
            state_difference = abs(negative_state_size - positive_state_size)
            if sum_difference > sum_tolerance + 1e-6:
                continue
            if state_difference > state_tolerance + 1e-6:
                continue
            # Both intervals must show the same direction and approximately
            # the same magnitude in state and sum.
            negative_cross_difference = abs(negative_sum_size - negative_state_size)
            positive_cross_difference = abs(positive_sum_size - positive_state_size)
            negative_cross_tolerance = max(
                PAIR_ABSOLUTE_TOLERANCE_LITERS,
                max(negative_sum_size, negative_state_size) * PAIR_RELATIVE_TOLERANCE,
            )
            positive_cross_tolerance = max(
                PAIR_ABSOLUTE_TOLERANCE_LITERS,
                max(positive_sum_size, positive_state_size) * PAIR_RELATIVE_TOLERANCE,
            )
            if negative_cross_difference > negative_cross_tolerance + 1e-6:
                continue
            if positive_cross_difference > positive_cross_tolerance + 1e-6:
                continue
            combined_difference = sum_difference + state_difference
            possible.append((time_distance, combined_difference, sum_difference, positive))

        if possible:
            _, _, _, match = min(possible, key=lambda item: (item[0], item[1], item[2]))
            paired[negative.key] = match
            used_positive.add(match.key)

    return paired, total_negative_sum_drops


def _interval_threshold_liters(
    point: StatisticPoint,
    threshold_liters_per_five_minutes: float,
) -> float | None:
    """Scale the configured five-minute limit to the statistic interval."""
    if point.interval_seconds is None or point.interval_seconds <= 0:
        return None
    return threshold_liters_per_five_minutes * (point.interval_seconds / 300.0)


def _is_meter_replacement_reset(point: StatisticPoint) -> bool:
    """Recognize a meter reset whose new reading was added to Recorder sum.

    Home Assistant may treat a lower absolute reading as a reset and add the
    new meter's current reading to the running sum. In that case the state
    delta is negative, while the sum delta closely matches the *current*
    absolute state. This is a legitimate meter-change transition, not water
    consumption in one statistics interval and not a correction candidate.
    """
    if (
        point.delta_state_liters is None
        or point.delta_sum_liters is None
        or point.current_state_liters is None
        or point.delta_state_liters >= -STATE_NEGATIVE_EPSILON_LITERS
        or point.delta_sum_liters <= SUM_NEGATIVE_EPSILON_LITERS
        or point.current_state_liters <= 0
    ):
        return False

    tolerance = max(
        RESET_MATCH_ABSOLUTE_TOLERANCE_LITERS,
        point.current_state_liters * RESET_MATCH_RELATIVE_TOLERANCE,
    )
    return abs(point.delta_sum_liters - point.current_state_liters) <= tolerance


def _is_automatic_positive_outlier(
    point: StatisticPoint,
    threshold_liters_per_five_minutes: float,
) -> bool:
    """Return True only for an extreme, independently confirmed positive jump.

    The configured threshold is expressed per five-minute interval. For older
    hourly statistics (or a longer gap at the edge of short-term retention),
    it is scaled by the actual distance between the two statistic timestamps.
    Both the running sum and the absolute meter state must exceed the limit
    and agree closely; otherwise the row remains a manual-review item.
    """
    if (
        point.delta_sum_liters is None
        or point.delta_state_liters is None
        or point.interval_seconds is None
        or point.interval_seconds <= 0
        or point.delta_sum_liters <= 0
        or point.delta_state_liters <= 0
        or threshold_liters_per_five_minutes <= 0
    ):
        return False

    allowed_liters = _interval_threshold_liters(
        point, threshold_liters_per_five_minutes
    )
    if allowed_liters is None:
        return False
    if (
        point.delta_sum_liters <= allowed_liters
        or point.delta_state_liters <= allowed_liters
    ):
        return False

    # Confirm that the recorder sum and absolute meter reading describe the
    # same jump. A small fixed tolerance covers rounding; 5% covers normal
    # statistical precision differences without accepting unrelated deltas.
    magnitude = max(abs(point.delta_sum_liters), abs(point.delta_state_liters))
    tolerance = max(2.0, magnitude * PAIR_RELATIVE_TOLERANCE)
    return abs(point.delta_sum_liters - point.delta_state_liters) <= tolerance


def _audit_candidate_set(
    points: list[StatisticPoint],
    candidates: list[Candidate],
    paired_sum: dict[tuple[str, int], StatisticPoint],
    automatic_positive_keys: set[tuple[str, int]],
    threshold_liters: float,
) -> dict[str, Any]:
    """Fail closed unless every correction meets the watermeter safety rules."""
    point_by_key = {point.key: point for point in points}
    paired_positive_keys = {point.key for point in paired_sum.values()}
    if len(paired_positive_keys) != len(paired_sum):
        raise RuntimeError(
            "Sicherheitsprüfung abgebrochen: Ein positives Statistikintervall wurde mehreren Gegensprüngen zugeordnet."
        )
    for negative_key, positive_point in paired_sum.items():
        negative_point = point_by_key.get(negative_key)
        if negative_point is None:
            raise RuntimeError("Sicherheitsprüfung abgebrochen: Negativer Paar-Endpunkt fehlt.")
        if (
            negative_point.delta_sum_liters is None
            or negative_point.delta_state_liters is None
            or positive_point.delta_sum_liters is None
            or positive_point.delta_state_liters is None
            or negative_point.delta_sum_liters >= -SUM_NEGATIVE_EPSILON_LITERS
            or negative_point.delta_state_liters >= -STATE_NEGATIVE_EPSILON_LITERS
            or positive_point.delta_sum_liters <= SUM_NEGATIVE_EPSILON_LITERS
            or positive_point.delta_state_liters <= STATE_NEGATIVE_EPSILON_LITERS
        ):
            raise RuntimeError(
                "Sicherheitsprüfung abgebrochen: Gegensprung ist nicht in Statistiksumme und Zählerstand bestätigt."
            )
    expected_keys = {
        point.key for point in points
        if point.delta_sum_liters is not None
        and point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS
    } | paired_positive_keys | automatic_positive_keys

    actual_keys = [(candidate.table, candidate.row_id) for candidate in candidates]
    if len(actual_keys) != len(set(actual_keys)):
        raise RuntimeError(
            "Sicherheitsprüfung abgebrochen: Ein Statistikintervall ist mehrfach zur Korrektur vorgemerkt."
        )
    if set(actual_keys) != expected_keys:
        raise RuntimeError(
            "Sicherheitsprüfung abgebrochen: Korrekturliste enthält fehlende oder nicht freigegebene Intervalle."
        )

    pair_endpoints = set(paired_sum) | paired_positive_keys
    for candidate in candidates:
        key = (candidate.table, candidate.row_id)
        point = point_by_key.get(key)
        if point is None or point.delta_sum_native is None or point.delta_sum_liters is None:
            raise RuntimeError("Sicherheitsprüfung abgebrochen: Statistikintervall nicht mehr eindeutig vorhanden.")
        if not math.isclose(candidate.delta_native, point.delta_sum_native, rel_tol=0.0, abs_tol=1e-12):
            raise RuntimeError("Sicherheitsprüfung abgebrochen: Statistikwert hat sich seit der Analyse geändert.")
        if not math.isclose(candidate.adjustment_native, -point.delta_sum_native, rel_tol=0.0, abs_tol=1e-12):
            raise RuntimeError("Sicherheitsprüfung abgebrochen: Korrekturbetrag ist nicht exakt gegenläufig.")
        if (
            point.delta_sum_liters > SUM_NEGATIVE_EPSILON_LITERS
            and key not in pair_endpoints
            and key not in automatic_positive_keys
        ):
            raise RuntimeError(
                "Sicherheitsprüfung abgebrochen: Positiver Verbrauch ist weder durch ein Gegensprung-Paar noch durch die Ausreißerregel freigegeben."
            )
        if point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS:
            continue
        if point.delta_sum_liters > SUM_NEGATIVE_EPSILON_LITERS:
            if key in paired_positive_keys:
                continue
            if key not in automatic_positive_keys or not _is_automatic_positive_outlier(
                point, threshold_liters
            ):
                raise RuntimeError(
                    "Sicherheitsprüfung abgebrochen: Positiver Summensprung erfüllt die automatische Ausreißerregel nicht."
                )
        else:
            raise RuntimeError("Sicherheitsprüfung abgebrochen: Nahezu unveränderte Summe darf nicht korrigiert werden.")

    return {
        "unique_intervals": len(actual_keys),
        "negative_sum_intervals": sum(
            1 for candidate in candidates if candidate.delta_liters < -SUM_NEGATIVE_EPSILON_LITERS
        ),
        "paired_positive_intervals": sum(
            1 for candidate in candidates
            if candidate.delta_liters > SUM_NEGATIVE_EPSILON_LITERS
            and (candidate.table, candidate.row_id) in paired_positive_keys
        ),
        "automatic_positive_outlier_intervals": len(automatic_positive_keys),
    }


def scan_database(
    db_path: Path,
    statistic_id: str,
    threshold_liters: float,
) -> tuple[list[Candidate], dict[str, Any], str, int, list[ScanEvent]]:
    """Scan both resolutions using meter monotonicity plus sum outliers.

    Negative absolute-state deltas are always examined, irrespective of the
    configurable large-jump threshold. A nearby positive state delta is paired
    for diagnostics only. State-only pairs must never authorize a sum correction.
    Negative sum deltas, confirmed paired rebounds, and extreme positive jumps
    confirmed by both state and sum are sent to Recorder. Raw state values are
    never rewritten.
    """
    with closing(_open_readonly(db_path)) as connection:
        metadata_id, unit = _get_metadata(connection, statistic_id)
        if not _table_exists(connection, "statistics"):
            raise RuntimeError("Tabelle statistics fehlt.")
        liters_per_unit = 1000.0 if unit in ("m³", "m3") else 1.0

        short_min_row = None
        if _table_exists(connection, "statistics_short_term"):
            short_min_row = connection.execute(
                "SELECT MIN(start_ts) FROM statistics_short_term WHERE metadata_id=?",
                (metadata_id,),
            ).fetchone()
        short_min = short_min_row[0] if short_min_row else None

        if short_min is None:
            points = _read_points(
                connection, "statistics", metadata_id, liters_per_unit
            )
        else:
            cutoff_hour = math.floor(float(short_min) / 3600.0) * 3600.0
            hourly_points = _read_points(
                connection,
                "statistics",
                metadata_id,
                liters_per_unit,
                max_start_ts=cutoff_hour,
            )
            # The last hourly row before the short-term retention edge is the
            # baseline for the first retained 5-minute row.
            seed_row = connection.execute(
                "SELECT start_ts, state, sum FROM statistics WHERE metadata_id=? AND start_ts < ? "
                "ORDER BY start_ts DESC LIMIT 1",
                (metadata_id, cutoff_hour),
            ).fetchone()
            seed_state = (
                float(seed_row["state"])
                if seed_row is not None and seed_row["state"] is not None
                else None
            )
            seed_sum = (
                float(seed_row["sum"])
                if seed_row is not None and seed_row["sum"] is not None
                else None
            )
            seed_ts = (
                float(seed_row["start_ts"])
                if seed_row is not None and seed_row["start_ts"] is not None
                else None
            )
            short_points = _read_points(
                connection,
                "statistics_short_term",
                metadata_id,
                liters_per_unit,
                initial_previous_state=seed_state,
                initial_previous_sum=seed_sum,
                initial_previous_ts=seed_ts,
            )
            points = hourly_points + short_points

    points.sort(key=lambda item: (item.start_ts, item.table))
    paired_state, negative_state_drops = _pair_jumps(
        points, value_field="delta_state_liters",
        epsilon_liters=STATE_NEGATIVE_EPSILON_LITERS,
    )
    paired_sum, negative_sum_drops = _pair_sum_jumps_with_state_validation(points)
    paired_state_count = len(paired_state)
    paired_sum_count = len(paired_sum)

    # Separate genuine meter replacement/reset transitions from unexplained
    # large positive sum jumps. The new absolute state must match the positive
    # Recorder sum delta; these intervals are reported for information only.
    meter_replacement_reset_rows: list[dict[str, Any]] = []
    meter_replacement_reset_keys: set[tuple[str, int]] = set()
    for point in points:
        if not _is_meter_replacement_reset(point):
            continue
        meter_replacement_reset_keys.add(point.key)
        meter_replacement_reset_rows.append(
            {
                "resolution": point.table_label,
                "timestamp_epoch": point.start_ts,
                "row_id": point.row_id,
                "new_meter_reading_liters": round(float(point.current_state_liters), 1),
                "delta_sum_liters": round(float(point.delta_sum_liters), 1),
                "delta_state_liters": round(float(point.delta_state_liters), 1),
            }
        )

    # A statistic interval can qualify through multiple rules; merge reasons
    # and retain a timestamp for its most relevant counterpart.
    reasons: dict[tuple[str, int], list[str]] = {}
    paired_timestamp: dict[tuple[str, int], float] = {}
    point_by_key = {point.key: point for point in points}

    def add_reason(point: StatisticPoint, reason: str, paired_time: float | None = None) -> None:
        reasons.setdefault(point.key, [])
        if reason not in reasons[point.key]:
            reasons[point.key].append(reason)
        if paired_time is not None:
            paired_timestamp[point.key] = paired_time

    for point in points:
        # A negative recorder consumption delta is impossible. A negative
        # absolute state can occur after the physical meter was replaced; it is
        # therefore diagnostic only unless the recorder sum itself is negative.
        if (
            point.delta_sum_liters is not None
            and point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS
        ):
            add_reason(point, "Negative Verbrauchsänderung (unmöglich)")
        elif (
            point.key not in meter_replacement_reset_keys
            and not _is_automatic_positive_outlier(point, threshold_liters)
            and point.delta_sum_liters is not None
            and _interval_threshold_liters(point, threshold_liters) is not None
            and point.delta_sum_liters > _interval_threshold_liters(point, threshold_liters)
        ):
            # A large sum change without a matching absolute meter-state
            # increase is retained for manual review, not auto-corrected.
            add_reason(point, "Großer positiver Summensprung – manuelle Prüfung")

        # A cumulative meter reading must never decrease. This check is also
        # independent of the configurable threshold.
        if (
            point.key not in meter_replacement_reset_keys
            and point.delta_state_liters is not None
            and point.delta_state_liters < -STATE_NEGATIVE_EPSILON_LITERS
        ):
            add_reason(point, "Negativer Zählerstandssprung (Zählerwechsel oder Messfehler)")

    # Include the near-equal positive rebound as well as the negative interval.
    for negative_key, positive in paired_state.items():
        negative = point_by_key[negative_key]
        add_reason(negative, "Negativer Zählerstandssprung (Gegensprung gefunden)", positive.start_ts)
        add_reason(positive, "Passender positiver Zählerstands-Gegensprung", negative.start_ts)

    for negative_key, positive in paired_sum.items():
        negative = point_by_key[negative_key]
        add_reason(negative, "Negative Statistiksumme (Gegensprung gefunden)", positive.start_ts)
        add_reason(positive, "Passender positiver Summen-Gegensprung", negative.start_ts)

    # Keep the two pairing domains strictly separate. A state jump can be
    # useful diagnostic evidence, but it must never authorize a correction
    # of the running consumption sum. Only a negative/positive *sum* pair may
    # make its positive endpoint correctable.
    paired_state_endpoint_keys: set[tuple[str, int]] = set()
    for negative_key, positive in paired_state.items():
        paired_state_endpoint_keys.add(negative_key)
        paired_state_endpoint_keys.add(positive.key)

    paired_sum_endpoint_keys: set[tuple[str, int]] = set()
    for negative_key, positive in paired_sum.items():
        paired_sum_endpoint_keys.add(negative_key)
        paired_sum_endpoint_keys.add(positive.key)

    # Positive one-off jumps are auto-corrected only when both the absolute
    # meter state and recorder sum exceed the configured flow limit and agree.
    automatic_positive_keys = {
        point.key
        for point in points
        if _is_automatic_positive_outlier(point, threshold_liters)
        and point.key not in paired_sum_endpoint_keys
    }
    for point in points:
        if point.key in automatic_positive_keys:
            add_reason(
                point,
                "Unplausibler positiver Sprung – Zählerstand und Statistiksumme stimmen überein",
            )

    candidates: list[Candidate] = []
    neutralized_state_drops = 0
    state_only_drops = 0
    for negative in points:
        if (
            negative.delta_state_liters is not None
            and negative.delta_state_liters < -STATE_NEGATIVE_EPSILON_LITERS
            and negative.delta_sum_liters is not None
            and abs(negative.delta_sum_liters) < SUM_ZERO_EPSILON_LITERS
        ):
            neutralized_state_drops += 1
        elif (
            negative.key not in paired_state_endpoint_keys
            and negative.delta_state_liters is not None
            and negative.delta_state_liters < -STATE_NEGATIVE_EPSILON_LITERS
            and negative.delta_sum_liters is not None
            and negative.delta_sum_liters >= -SUM_NEGATIVE_EPSILON_LITERS
            and _interval_threshold_liters(negative, threshold_liters) is not None
            and negative.delta_sum_liters < _interval_threshold_liters(negative, threshold_liters)
        ):
            # The raw/state reading moved backwards, but its running sum does
            # not contain a negative or large positive jump. Do not zero an
            # otherwise plausible small consumption interval automatically.
            state_only_drops += 1

    for key, why in reasons.items():
        point = point_by_key[key]
        # Correct only a demonstrably invalid running-sum delta: any negative
        # delta, a confirmed pair endpoint, or a strict positive outlier.
        # A negative raw state alone must never cause us to erase ordinary
        # positive consumption from the sum.
        if point.delta_sum_native is None or point.delta_sum_liters is None:
            continue
        sum_is_negative = point.delta_sum_liters < -SUM_NEGATIVE_EPSILON_LITERS
        is_confirmed_positive_pair_endpoint = (
            key in paired_sum_endpoint_keys
            and point.delta_sum_liters > SUM_NEGATIVE_EPSILON_LITERS
        )
        is_automatic_positive_outlier = key in automatic_positive_keys
        # Positive deltas may be corrected when either the established
        # negative/positive pair rule confirms them or the strict rate-and-
        # state validation above identifies an impossible single-interval jump.
        if not (
            sum_is_negative
            or is_confirmed_positive_pair_endpoint
            or is_automatic_positive_outlier
        ):
            continue
        if abs(point.delta_sum_liters) < SUM_ZERO_EPSILON_LITERS:
            continue
        candidates.append(
            Candidate(
                table=point.table,
                table_label=point.table_label,
                row_id=point.row_id,
                start_ts=point.start_ts,
                delta_native=point.delta_sum_native,
                delta_liters=point.delta_sum_liters,
                delta_state_liters=point.delta_state_liters,
                reason="; ".join(why),
                paired_timestamp=paired_timestamp.get(key),
            )
        )

    # Build connected groups from the state-pair and sum-pair relationships.
    # This is presentation-only: the correction list still contains each
    # unique recorder interval exactly once.
    parent: dict[tuple[str, int], tuple[str, int]] = {point.key: point.key for point in points}

    def find(key: tuple[str, int]) -> tuple[str, int]:
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != key:
            next_key = parent[key]
            parent[key] = root
            key = next_key
        return root

    def union(left: tuple[str, int], right: tuple[str, int]) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    linked_keys: set[tuple[str, int]] = set()
    # Only sum-pairs connect correctable intervals. State-only pairs remain
    # diagnostics and must not change which consumption intervals are fixed.
    for negative_key, positive in paired_sum.items():
        union(negative_key, positive.key)
        linked_keys.add(negative_key)
        linked_keys.add(positive.key)

    # Also merge successive anomaly intervals into a single physical episode
    # when they occur close together at the same resolution. This turns long
    # oscillation sequences into one reviewable event rather than dozens of
    # near-duplicate rows. It does not change the correction intervals.
    candidate_keys_by_table: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        candidate_keys_by_table.setdefault(candidate.table, []).append(candidate)
    cluster_gap_seconds = EVENT_CLUSTER_GAP_MINUTES * 60
    for table_candidates in candidate_keys_by_table.values():
        table_candidates.sort(key=lambda item: item.start_ts)
        for previous_candidate, current_candidate in zip(table_candidates, table_candidates[1:]):
            if current_candidate.start_ts - previous_candidate.start_ts <= cluster_gap_seconds:
                union(
                    (previous_candidate.table, previous_candidate.row_id),
                    (current_candidate.table, current_candidate.row_id),
                )

    candidates.sort(key=lambda item: (item.start_ts, item.table))
    grouped: dict[tuple[str, int], list[Candidate]] = {}
    for candidate in candidates:
        grouped.setdefault(find((candidate.table, candidate.row_id)), []).append(candidate)

    events: list[ScanEvent] = []
    updated_candidates: list[Candidate] = []
    ordered_groups = sorted(
        grouped.items(),
        key=lambda item: min(candidate.start_ts for candidate in item[1]),
    )
    for event_number, (root, group_candidates) in enumerate(ordered_groups, start=1):
        group_candidates.sort(key=lambda item: (item.start_ts, item.table))
        is_paired = any(find(key) == root for key in linked_keys)
        if is_paired:
            kind = (
                "Gegensprung-/Fehlerfolge"
                if len(group_candidates) > 1
                else "Gegensprung – ein Summenintervall zu korrigieren"
            )
        elif len(group_candidates) > 1:
            kind = "Zeitlich zusammenhängende Fehlerfolge"
        else:
            candidate = group_candidates[0]
            kind = (
                "Negative Verbrauchsänderung"
                if candidate.delta_liters < 0
                else "Automatischer positiver Messausreißer"
                if (candidate.table, candidate.row_id) in automatic_positive_keys
                else "Große positive Verbrauchsänderung"
            )
        event_id = f"E{event_number:03d}"
        event_candidates = tuple(
            replace(candidate, event_id=event_id, event_kind=kind)
            for candidate in group_candidates
        )
        updated_candidates.extend(event_candidates)
        events.append(
            ScanEvent(
                event_id=event_id,
                kind=kind,
                start_ts=min(candidate.start_ts for candidate in group_candidates),
                end_ts=max(candidate.start_ts for candidate in group_candidates),
                candidates=event_candidates,
            )
        )

    audit = _audit_candidate_set(
        points, candidates, paired_sum, automatic_positive_keys, threshold_liters
    )
    manual_review_rows = [
        {
            "resolution": point.table_label,
            "timestamp_epoch": point.start_ts,
            "row_id": point.row_id,
            "delta_sum_liters": round(float(point.delta_sum_liters), 1),
            "delta_state_liters": (
                round(float(point.delta_state_liters), 1)
                if point.delta_state_liters is not None else None
            ),
        }
        for point in points
        if point.delta_sum_liters is not None
        and _interval_threshold_liters(point, threshold_liters) is not None
        and point.delta_sum_liters > _interval_threshold_liters(point, threshold_liters)
        and point.key not in paired_sum_endpoint_keys
        and point.key not in automatic_positive_keys
        and point.key not in meter_replacement_reset_keys
    ]

    summary = {
        "safety_audit_passed": 1,
        "audit_unique_intervals": audit["unique_intervals"],
        "audit_negative_sum_intervals": audit["negative_sum_intervals"],
        "audit_paired_positive_intervals": audit["paired_positive_intervals"],
        "manual_review_positive_sum_count": len(manual_review_rows),
        "manual_review_positive_sum_rows": manual_review_rows,
        "meter_replacement_reset_count": len(meter_replacement_reset_rows),
        "meter_replacement_reset_rows": meter_replacement_reset_rows,
        "automatic_positive_outlier_count": len(automatic_positive_keys),
        "negative_state_drops": negative_state_drops,
        "paired_state_events": paired_state_count,
        "negative_sum_drops": negative_sum_drops,
        "paired_sum_events": paired_sum_count,
        "neutralized_state_drops": neutralized_state_drops,
        "state_only_drops": state_only_drops,
        "event_count": len(events),
    }
    return updated_candidates, summary, unit, metadata_id, events


def _summary_message(
    candidates: list[Candidate], summary: dict[str, Any], threshold_liters: float
) -> str:
    parts: list[str] = []
    if candidates:
        parts.append(
            f"{summary.get('event_count', len(candidates))} Fehlerereignis(se) mit "
            f"{len(candidates)} zu korrigierenden Statistikintervall(en) gefunden. "
            "Negative Summenänderungen werden immer berücksichtigt. Positive "
            "Sprünge werden bei einem bestätigten Gegensprung oder bei einer "
            "Überschreitung der Durchflussgrenze mit übereinstimmendem Zählerstand "
            "und Statistiksumme korrigiert."
        )
    else:
        parts.append("Keine Statistik-Summenkorrektur erforderlich.")

    negative_state_count = summary.get("negative_state_drops", 0)
    paired_state_count = summary.get("paired_state_events", 0)
    negative_sum_count = summary.get("negative_sum_drops", 0)
    paired_sum_count = summary.get("paired_sum_events", 0)
    neutralized_count = summary.get("neutralized_state_drops", 0)
    state_only_count = summary.get("state_only_drops", 0)

    if negative_state_count:
        parts.append(
            f"{negative_state_count} negative Zählerstandsänderung(en) erkannt; "
            f"{paired_state_count} mit passendem positivem Zählerstandssprung gepaart. "
            "Diese Zählerstandspaare dienen nur der Diagnose und lösen allein "
            "keine Verbrauchskorrektur aus."
        )
    if negative_sum_count:
        parts.append(
            f"{negative_sum_count} negative Verbrauchsänderung(en) erkannt; "
            f"{paired_sum_count} mit passendem positivem Summensprung gepaart."
        )
    if neutralized_count:
        parts.append(
            f"Bei {neutralized_count} negativen Zählerstandsänderung(en) ist die "
            "Statistiksumme bereits unverändert; dafür ist keine weitere Korrektur nötig."
        )
    if state_only_count:
        parts.append(
            f"{state_only_count} weitere negative Zählerstandsänderung(en) haben "
            "keine negative oder große positive Summenänderung; sie werden angezeigt, "
            "aber nicht automatisch korrigiert."
        )
    automatic_positive_count = summary.get("automatic_positive_outlier_count", 0)
    if automatic_positive_count:
        parts.append(
            f"{automatic_positive_count} unplausible positive Sprünge über "
            f"{threshold_liters:,.0f} l je 5 Minuten stimmen in Zählerstand und "
            "Statistiksumme überein und sind zur automatischen Korrektur freigegeben."
        )
    meter_reset_count = summary.get("meter_replacement_reset_count", 0)
    if meter_reset_count:
        parts.append(
            f"{meter_reset_count} Zählerwechsel-/Reset-Übergang(e) erkannt: "
            "Der neue absolute Zählerstand entspricht dem positiven Statistikzuwachs. "
            "Diese Intervalle werden nur angezeigt und nicht korrigiert."
        )
    manual_review_count = summary.get("manual_review_positive_sum_count", 0)
    if manual_review_count:
        parts.append(
            f"{manual_review_count} große positive Summenänderung(en) über "
            f"{threshold_liters:,.0f} l je 5 Minuten erfüllen die zusätzliche "
            "Zählerstandsprüfung nicht und bleiben zur manuellen Prüfung stehen."
        )
    parts.append(
        f"Sicherheitsprüfung bestanden: {summary.get('audit_unique_intervals', len(candidates))} "
        "eindeutige Korrekturintervalle; positive Einzelkorrekturen sind nur nach "
        "der strengen Durchfluss- und State-/Summen-Prüfung zugelassen."
    )
    return " ".join(parts)


def create_online_backup(db_path: Path, backup_dir: Path) -> Path:
    """Create and integrity-check an online SQLite backup."""
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass
    backup_path = backup_dir / f"home-assistant_v2-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
    source = _open_readonly(db_path)
    destination = sqlite3.connect(str(backup_path), timeout=30)
    try:
        source.backup(destination, pages=1000, sleep=0.1)
        destination.commit()
    finally:
        destination.close()
        source.close()
    try:
        os.chmod(backup_path, 0o600)
    except OSError:
        pass
    check = sqlite3.connect(f"file:{backup_path.resolve()}?mode=ro", uri=True)
    try:
        result = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if result != "ok":
        raise RuntimeError(f"Backup-Integritätsprüfung fehlgeschlagen: {result}")
    return backup_path


def prune_old_backups(backup_dir: Path, protected_backup: Path) -> tuple[list[str], list[str]]:
    """Keep the newest backups and never delete the backup from the current fix."""
    removed: list[str] = []
    errors: list[str] = []

    try:
        resolved_dir = backup_dir.resolve(strict=True)
        protected = protected_backup.resolve(strict=True)
        if protected.parent != resolved_dir or not protected.is_file():
            return [], ["Die aktuelle Sicherung liegt nicht im erwarteten Sicherungsverzeichnis."]
    except OSError as err:
        return [], [f"Die aktuelle Sicherung konnte nicht geprüft werden: {err}"]

    backups: list[Path] = []
    try:
        for path in backup_dir.glob("home-assistant_v2-*.db"):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                backups.append(path)
            except OSError as err:
                errors.append(f"{path.name}: {err}")
    except OSError as err:
        return [], errors + [str(err)]

    # The generated names start with YYYYMMDD-HHMMSS-microseconds, so
    # descending filename order is chronological and independent of mtime.
    backups.sort(key=lambda path: path.name, reverse=True)

    paths_by_resolved: dict[Path, Path] = {}
    for path in backups:
        try:
            paths_by_resolved[path.resolve(strict=True)] = path
        except OSError as err:
            errors.append(f"{path.name}: {err}")

    if protected not in paths_by_resolved:
        return [], errors + ["Die aktuelle Sicherung wurde in der Sicherungsliste nicht gefunden."]

    keep = backups[:BACKUP_RETENTION_COUNT]
    keep_resolved = set()
    for path in keep:
        try:
            keep_resolved.add(path.resolve(strict=True))
        except OSError as err:
            errors.append(f"{path.name}: {err}")

    # Always include the current backup while keeping the configured maximum.
    if protected not in keep_resolved:
        keep = backups[: max(0, BACKUP_RETENTION_COUNT - 1)] + [paths_by_resolved[protected]]
        keep_resolved = set()
        for path in keep:
            try:
                keep_resolved.add(path.resolve(strict=True))
            except OSError as err:
                errors.append(f"{path.name}: {err}")

    for path in backups:
        try:
            resolved = path.resolve(strict=True)
        except OSError as err:
            errors.append(f"{path.name}: {err}")
            continue
        if resolved in keep_resolved:
            continue

        try:
            path.unlink()
        except OSError as err:
            errors.append(f"{path.name}: {err}")
            continue

        removed.append(path.name)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{path}{suffix}")
            try:
                if not sidecar.is_symlink() and sidecar.is_file():
                    sidecar.unlink()
            except OSError as err:
                errors.append(f"{sidecar.name}: {err}")

    return removed, errors


def candidates_verified(db_path: Path, candidates: list[Candidate], metadata_id: int) -> bool:
    """Check that every corrected interval now has a zero sum delta."""
    with closing(_open_readonly(db_path)) as connection:
        for candidate in candidates:
            row = connection.execute(
                f"SELECT start_ts, sum FROM {candidate.table} WHERE id=? AND metadata_id=?",
                (candidate.row_id, metadata_id),
            ).fetchone()
            if row is None or row["sum"] is None:
                return False
            previous = connection.execute(
                f"SELECT sum FROM {candidate.table} WHERE metadata_id=? AND start_ts < ? "
                "AND sum IS NOT NULL ORDER BY start_ts DESC LIMIT 1",
                (metadata_id, row["start_ts"]),
            ).fetchone()
            if previous is None and candidate.table == "statistics_short_term":
                cutoff_hour = math.floor(float(row["start_ts"]) / 3600.0) * 3600.0
                previous = connection.execute(
                    "SELECT sum FROM statistics WHERE metadata_id=? AND start_ts < ? "
                    "AND sum IS NOT NULL ORDER BY start_ts DESC LIMIT 1",
                    (metadata_id, cutoff_hour),
                ).fetchone()
            if previous is None or previous["sum"] is None:
                return False
            if abs(float(row["sum"]) - float(previous["sum"])) > VERIFY_TOLERANCE_NATIVE:
                return False
    return True


class WatermeterCleanupManager:
    """Coordinate scans and Recorder-native corrections."""

    def __init__(self, hass: HomeAssistant, statistic_id: str, threshold_liters: float) -> None:
        self.hass = hass
        self.statistic_id = statistic_id
        self.threshold_liters = threshold_liters
        self.db_path = Path(hass.config.path(DEFAULT_DATABASE_PATH))
        self.backup_dir = Path(hass.config.path("watermeter_backups"))
        self.candidates: list[Candidate] = []
        self.events: list[ScanEvent] = []
        self.unit = "m³"
        self.metadata_id: int | None = None
        self.last_scan: str | None = None
        self.status = "Noch nicht geprüft"
        self.message = "Bitte zuerst eine Ausreißersuche starten."
        self.backup_file: str | None = None
        self.busy = False
        self.negative_state_drops = 0
        self.paired_state_events = 0
        self.negative_sum_drops = 0
        self.paired_sum_events = 0
        self.neutralized_state_drops = 0
        self.state_only_drops = 0
        self.manual_review_positive_sum_rows: list[dict[str, Any]] = []
        self.meter_replacement_reset_rows: list[dict[str, Any]] = []
        self.automatic_positive_outlier_count = 0
        self.safety_audit_passed = False
        self.audit_unique_intervals = 0
        self.audit_negative_sum_intervals = 0
        self.audit_paired_positive_intervals = 0
        self._lock = asyncio.Lock()

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _clear_scan_state(self) -> None:
        """Clear old scan output before a fresh safety-sensitive analysis."""
        self.candidates = []
        self.events = []
        self.manual_review_positive_sum_rows = []
        self.meter_replacement_reset_rows = []
        self.automatic_positive_outlier_count = 0
        self.safety_audit_passed = False
        self.audit_unique_intervals = 0
        self.audit_negative_sum_intervals = 0
        self.audit_paired_positive_intervals = 0
        self.negative_state_drops = 0
        self.paired_state_events = 0
        self.negative_sum_drops = 0
        self.paired_sum_events = 0
        self.neutralized_state_drops = 0
        self.state_only_drops = 0

    def _save_scan_result(
        self,
        result: tuple[list[Candidate], dict[str, Any], str, int, list[ScanEvent]],
    ) -> None:
        candidates, summary, unit, metadata_id, events = result
        self.candidates = candidates
        self.events = events
        self.negative_state_drops = summary["negative_state_drops"]
        self.paired_state_events = summary["paired_state_events"]
        self.negative_sum_drops = summary["negative_sum_drops"]
        self.paired_sum_events = summary["paired_sum_events"]
        self.neutralized_state_drops = summary["neutralized_state_drops"]
        self.state_only_drops = summary.get("state_only_drops", 0)
        self.manual_review_positive_sum_rows = summary.get("manual_review_positive_sum_rows", [])
        self.meter_replacement_reset_rows = summary.get("meter_replacement_reset_rows", [])
        self.automatic_positive_outlier_count = int(
            summary.get("automatic_positive_outlier_count", 0)
        )
        self.safety_audit_passed = bool(summary.get("safety_audit_passed", 0))
        self.audit_unique_intervals = int(summary.get("audit_unique_intervals", 0))
        self.audit_negative_sum_intervals = int(summary.get("audit_negative_sum_intervals", 0))
        self.audit_paired_positive_intervals = int(summary.get("audit_paired_positive_intervals", 0))
        self.unit = unit
        self.metadata_id = metadata_id

    async def async_scan(self) -> None:
        """Run a read-only scan."""
        async with self._lock:
            self.busy = True
            self._clear_scan_state()
            self.status = "Suche läuft"
            self.message = "Die Statistik wird untersucht. Es werden keine Daten verändert."
            self._notify()
            try:
                result = await self.hass.async_add_executor_job(
                    scan_database, self.db_path, self.statistic_id, self.threshold_liters
                )
                self._save_scan_result(result)
                self.last_scan = dt_util.now().isoformat(timespec="seconds")
                if self.candidates:
                    self.status = "Ausreißer gefunden"
                elif self.negative_state_drops or self.negative_sum_drops:
                    self.status = "Keine Summenkorrektur nötig"
                else:
                    self.status = "Keine Ausreißer"
                self.message = _summary_message(
                    self.candidates,
                    {
                        "negative_state_drops": self.negative_state_drops,
                        "paired_state_events": self.paired_state_events,
                        "negative_sum_drops": self.negative_sum_drops,
                        "paired_sum_events": self.paired_sum_events,
                        "neutralized_state_drops": self.neutralized_state_drops,
                        "state_only_drops": self.state_only_drops,
                        "meter_replacement_reset_count": len(self.meter_replacement_reset_rows),
                        "manual_review_positive_sum_count": len(self.manual_review_positive_sum_rows),
                        "automatic_positive_outlier_count": self.automatic_positive_outlier_count,
                        "event_count": len(self.events),
                    },
                    self.threshold_liters,
                )
            except Exception as err:  # noqa: BLE001 - report errors in the UI
                self.status = "Fehler"
                self.message = str(err)
            finally:
                self.busy = False
                self._notify()

    async def async_fix(self) -> None:
        """Back up, queue Recorder corrections, then verify them."""
        async with self._lock:
            self.busy = True
            self._clear_scan_state()
            self.status = "Korrektur läuft"
            self.message = "Suche Korrekturkandidaten und bereite die Sicherung vor."
            self._notify()
            try:
                result = await self.hass.async_add_executor_job(
                    scan_database, self.db_path, self.statistic_id, self.threshold_liters
                )
                self._save_scan_result(result)
                candidates = list(self.candidates)
                event_count_before_fix = len(self.events)
                if not self.safety_audit_passed or self.audit_unique_intervals != len(candidates):
                    raise RuntimeError(
                        "Sicherheitsprüfung nicht bestanden. Es wurde nichts korrigiert; bitte Support/Protokoll prüfen."
                    )
                if not candidates:
                    self.status = "Keine Korrektur nötig"
                    self.message = _summary_message(
                        self.candidates,
                        {
                            "negative_state_drops": self.negative_state_drops,
                            "paired_state_events": self.paired_state_events,
                            "negative_sum_drops": self.negative_sum_drops,
                            "paired_sum_events": self.paired_sum_events,
                            "neutralized_state_drops": self.neutralized_state_drops,
                            "state_only_drops": self.state_only_drops,
                            "manual_review_positive_sum_count": len(self.manual_review_positive_sum_rows),
                            "meter_replacement_reset_count": len(self.meter_replacement_reset_rows),
                            "event_count": len(self.events),
                        },
                        self.threshold_liters,
                    )
                    return

                self.message = (
                    f"Sichere Datenbank und korrigiere {len(self.events)} Ereignis(se) "
                    f"in {len(candidates)} Statistikintervall(en)."
                )
                self._notify()
                backup_path = await self.hass.async_add_executor_job(
                    create_online_backup, self.db_path, self.backup_dir
                )
                self.backup_file = str(backup_path)

                # Use the same Recorder operation as recorder/adjust_sum_statistics.
                # It changes only the running sum, never the raw sensor state.
                recorder = get_instance(self.hass)
                for candidate in candidates:
                    start_time = datetime.fromtimestamp(candidate.start_ts, tz=timezone.utc)
                    recorder.async_adjust_statistics(
                        self.statistic_id,
                        start_time,
                        candidate.adjustment_native,
                        self.unit,
                    )

                deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
                verified = False
                while time.monotonic() < deadline:
                    verified = await self.hass.async_add_executor_job(
                        candidates_verified, self.db_path, candidates, self.metadata_id
                    )
                    if verified:
                        break
                    await asyncio.sleep(2)

                remaining_result = await self.hass.async_add_executor_job(
                    scan_database, self.db_path, self.statistic_id, self.threshold_liters
                )
                self._save_scan_result(remaining_result)
                self.last_scan = dt_util.now().isoformat(timespec="seconds")
                if verified and not self.candidates:
                    self.status = "Bereinigung erfolgreich"
                    self.message = (
                        f"Alle {len(candidates)} Statistikintervalle in {event_count_before_fix} "
                        "Ereignis(sen) wurden überprüft. Keine weitere Summenkorrektur erforderlich."
                    )
                    if self.neutralized_state_drops:
                        self.message += (
                            f" {self.neutralized_state_drops} negative Zählerstandsänderung(en) "
                            "bleiben im Rohwert sichtbar, haben aber keine Wirkung mehr auf die Statistiksumme."
                        )
                    if self.meter_replacement_reset_rows:
                        self.message += (
                            f" {len(self.meter_replacement_reset_rows)} Zählerwechsel-/Reset-Übergang(e) "
                            "wurden erkannt und ausdrücklich nicht korrigiert."
                        )
                    try:
                        removed_backups, cleanup_errors = await self.hass.async_add_executor_job(
                            prune_old_backups, self.backup_dir, backup_path
                        )
                        if removed_backups:
                            self.message += (
                                f" {len(removed_backups)} ältere Datenbanksicherung(en) "
                                f"wurden entfernt; maximal {BACKUP_RETENTION_COUNT} bleiben erhalten."
                            )
                        else:
                            self.message += (
                                f" Sicherungsaufbewahrung geprüft; maximal "
                                f"{BACKUP_RETENTION_COUNT} Sicherungen bleiben erhalten."
                            )
                        if cleanup_errors:
                            self.message += (
                                " Hinweis: Bei der Sicherungsbereinigung gab es Fehler: "
                                + "; ".join(cleanup_errors[:3])
                            )
                    except Exception as cleanup_err:  # noqa: BLE001
                        self.message += (
                            f" Warnung: Automatische Sicherungsbereinigung fehlgeschlagen: {cleanup_err}"
                        )
                elif verified:
                    self.status = "Korrekturen geprüft"
                    self.message = (
                        f"{len(candidates)} Korrekturen wurden geprüft; "
                        f"{len(self.candidates)} weitere Korrekturkandidat(en) sind noch vorhanden."
                    )
                else:
                    self.status = "Prüfung unvollständig"
                    self.message = (
                        "Der Recorder hat die Korrekturen erhalten, aber nicht alle konnten "
                        "innerhalb des Zeitlimits bestätigt werden. Bitte nicht blind erneut korrigieren."
                    )
            except Exception as err:  # noqa: BLE001 - report errors in the UI
                self.status = "Fehler"
                self.message = str(err)
            finally:
                self.busy = False
                self._notify()
