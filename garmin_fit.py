"""FIT activity-file analysis for the Garmin MCP connector.

The original FIT file recorded by the head unit is the most complete and the
only *documented* source of ride data: per-second power with left/right
balance, torque effectiveness and pedal smoothness, temperature, every lap,
the sensors that were paired (ANT+ id, battery, firmware) and events such as
a power-meter calibration. Garmin Connect's web API exposes only a part of
this, under undocumented names.

This module has no dependency on the MCP server or on Garmin Connect: it
takes FIT bytes and returns plain dicts, so it can be tested offline.
Every numeric field carries its unit in the name (_w, _bpm, _rpm, _c, _s,
_min, _km, _m, _pct, _kj, _v, _h).
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

ANALYSIS_VERSION = 2
_MAX_GAP_S = 10          # longer gaps between records = pause, not filled
_MAX_SPAN_S = 72 * 3600  # refuse files whose timestamps span more than this
# ANT+ device-type numbers, for old head units that write only the number.
_ANTPLUS_TYPES = {11: "bike_power", 17: "fitness_equipment", 120: "heart_rate", 121: "bike_speed_cadence",
                  122: "bike_cadence", 123: "bike_speed", 34: "shifting", 40: "bike_radar", 35: "bike_light",
                  25: "env_sensor", 31: "muscle_oxygen", 46: "bike_aero"}
_FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)
_BEST_DURATIONS_S = (5, 30, 60, 300, 600, 1200, 3600)
_POWER_BANDS_W = (0, 100, 150, 200, 250, 300, 400)
_CADENCE_BANDS_RPM = (0, 60, 70, 80, 90, 100)
# Coggan zones as % of FTP: upper bound of Z1..Z6 (Z7 is everything above).
_COGGAN_UPPER_PCT = (55, 75, 90, 105, 120, 150)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def extract_fit(payload: bytes) -> bytes:
    """Return the FIT bytes from Garmin's "original" download (a zip) or a bare FIT."""
    if payload[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(payload)) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".fit")]
            if not names:
                raise ValueError(
                    "the original file is not a FIT (" + ", ".join(z.namelist()[:3]) + "): "
                    "the activity was probably imported as GPX/TCX"
                )
            return z.read(max(names, key=lambda n: z.getinfo(n).file_size))
    if payload[8:12] != b".FIT":
        raise ValueError("not a FIT file")
    return payload


def decode(fit_bytes: bytes) -> dict[str, list[dict[str, Any]]]:
    """Decode FIT bytes into {"record_mesgs": [...], "lap_mesgs": [...], ...}."""
    from garmin_fit_sdk import Decoder, Stream  # lazy: keeps server start-up light

    stream = Stream.from_byte_array(bytearray(fit_bytes))
    decoder = Decoder(stream)
    if not decoder.is_fit():
        raise ValueError("not a FIT file")
    messages, errors = decoder.read()
    if not messages.get("record_mesgs") and errors:
        raise ValueError(f"FIT decode failed: {errors[0]}")
    return messages


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _r(v: Any, nd: int = 0) -> float | int | None:
    if not _is_num(v):
        return None
    out = round(float(v), nd)
    return int(out) if nd == 0 else out


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _hms(seconds: Any) -> str | None:
    if not _is_num(seconds) or seconds < 0:
        return None
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _left_pct(value: Any, hundredths: bool) -> float | None:
    """Decode FIT left_right_balance into the LEFT leg's share in percent.

    Records use one byte (0x80 = "value is the right side", low 7 bits = %);
    laps and sessions use two bytes (0x8000 flag, low 14 bits = % x 100).
    Without the flag the side is unknown, so nothing is returned.
    """
    if not _is_num(value):
        return None            # the SDK renders the bare flag/mask values as strings
    v = int(value)
    flag, mask, scale = (0x8000, 0x3FFF, 100.0) if hundredths else (0x80, 0x7F, 1.0)
    if not v & flag:
        return None
    right = (v & mask) / scale
    if not 0 < right < 100:
        return None
    return 100.0 - right


def _dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if _is_num(v):
        return _FIT_EPOCH + timedelta(seconds=float(v))
    return None


# ---------------------------------------------------------------------------
# Per-second series
# ---------------------------------------------------------------------------

_SERIES = {
    "power": ("power",),
    "hr": ("heart_rate",),
    "cadence": ("cadence",),
    "speed": ("enhanced_speed", "speed"),
    "altitude": ("enhanced_altitude", "altitude"),
    "temp": ("temperature",),
    "distance": ("distance",),
    "te_left": ("left_torque_effectiveness",),
    "te_right": ("right_torque_effectiveness",),
    "ps_left": ("left_pedal_smoothness",),
    "ps_right": ("right_pedal_smoothness",),
    "ps_combined": ("combined_pedal_smoothness",),
}


def _build_series(records: list[dict[str, Any]]) -> tuple[datetime | None, dict[str, list[float | None]]]:
    """1 Hz arrays indexed by seconds since the first record (None in pauses)."""
    pts: list[tuple[float, dict[str, Any]]] = []
    t0: datetime | None = None
    for rec in records:
        ts = _dt(rec.get("timestamp"))
        if ts is None:
            continue
        if t0 is None:
            t0 = ts
        pts.append(((ts - t0).total_seconds(), rec))
    pts = sorted((p for p in pts if p[0] >= 0), key=lambda p: p[0])
    n = int(pts[-1][0]) + 1 if pts else 0
    if n > _MAX_SPAN_S:
        raise ValueError(f"records span {n // 3600} h: not a single activity (corrupt timestamps?)")
    series: dict[str, list[float | None]] = {k: [None] * n for k in (*_SERIES, "left", "recorded")}
    for i, (t, rec) in enumerate(pts):
        t_next = pts[i + 1][0] if i + 1 < len(pts) else t + 1
        end = t_next if t_next - t <= _MAX_GAP_S else t + 1
        span = range(int(t), min(n, max(int(t) + 1, int(end))))
        values: dict[str, float | None] = {}
        for name, keys in _SERIES.items():
            v = next((rec[k] for k in keys if _is_num(rec.get(k))), None)
            values[name] = float(v) if v is not None else None
        values["left"] = _left_pct(rec.get("left_right_balance"), hundredths=False)
        for sec in span:
            series["recorded"][sec] = 1.0
            for name, v in values.items():
                if v is not None:
                    series[name][sec] = v
    return t0, series


def _single_side(s: dict[str, list[float | None]]) -> str | None:
    """Detect a meter that sends pedalling data for one leg only.

    Such a meter writes a constant 0 for the other leg's torque
    effectiveness and pedal smoothness. Those zeros are not measurements:
    they are blanked here, and the side that does report is returned.
    """
    side = None
    for dead, live, name in (("left", "right", "right"), ("right", "left", "left")):
        dead_vals = [v for k in ("te_", "ps_") for v in s[k + dead] if v is not None]
        live_vals = [v for k in ("te_", "ps_") for v in s[k + live] if v is not None]
        if dead_vals and live_vals and max(dead_vals) == 0 and max(live_vals) > 0:
            s["te_" + dead] = [None] * len(s["te_" + dead])
            s["ps_" + dead] = [None] * len(s["ps_" + dead])
            side = name
    return side


def _vals(arr: list[float | None], a: int, b: int) -> list[float]:
    return [v for v in arr[a:b] if v is not None]


def _np(power: list[float]) -> float | None:
    """Normalized Power over a pause-free 1 Hz power list."""
    if len(power) < 30:
        return None
    window = sum(power[:30])
    acc = (window / 30) ** 4
    count = 1
    for i in range(30, len(power)):
        window += power[i] - power[i - 30]
        acc += (window / 30) ** 4
        count += 1
    return (acc / count) ** 0.25


def _weighted_left(s: dict[str, list[float | None]], a: int, b: int) -> float | None:
    """Power-weighted left share: the split of the work, not of the time."""
    num = den = 0.0
    for p, left in zip(s["power"][a:b], s["left"][a:b]):
        if p is not None and left is not None and p > 0:
            num += p * left
            den += p
    return num / den if den else None


def _ascent(alt: list[float | None], a: int, b: int) -> float | None:
    """Sum of climbs on 10 s-smoothed altitude, ignoring bumps under 1 m."""
    xs = _vals(alt, a, b)
    if len(xs) < 20:
        return None
    k = 10
    smooth = [sum(xs[i:i + k]) / k for i in range(0, len(xs) - k + 1)]
    gain, ref = 0.0, smooth[0]
    for v in smooth[1:]:
        if v - ref >= 1.0:
            gain += v - ref
            ref = v
        elif v < ref:
            ref = v
    return gain


def _segment(s: dict[str, list[float | None]], a: int, b: int) -> dict[str, Any]:
    """Stats for seconds [a, b) computed from the per-second records."""
    a, b = max(0, a), min(len(s["power"]), b)
    power = _vals(s["power"], a, b)
    hr = _vals(s["hr"], a, b)
    cad = [c for c in _vals(s["cadence"], a, b) if c > 0]
    dist = _vals(s["distance"], a, b)
    temp = _vals(s["temp"], a, b)
    rec_s = len(_vals(s["recorded"], a, b))
    avg_p, avg_hr = _mean(power), _mean(hr)
    left = _weighted_left(s, a, b)
    ascent = _ascent(s["altitude"], a, b)
    out: dict[str, Any] = {
        "recorded_s": rec_s,
        "distance_km": _r((dist[-1] - dist[0]) / 1000, 2) if len(dist) > 1 else None,
        "ascent_m": _r(ascent),
        "vam_m_per_h": _r(ascent / rec_s * 3600) if ascent and rec_s >= 300 else None,
        "avg_power_w": _r(avg_p),
        "np_w": _r(_np(power)),
        "max_power_w": _r(max(power)) if power else None,
        "work_kj": _r(sum(power) / 1000) if power else None,
        "avg_hr_bpm": _r(avg_hr),
        "max_hr_bpm": _r(max(hr)) if hr else None,
        "avg_cadence_rpm": _r(_mean(cad)),
        "w_per_bpm": _r(avg_p / avg_hr, 2) if avg_p and avg_hr else None,
        "left_pct": _r(left, 1),
        "right_pct": _r(100 - left, 1) if left is not None else None,
        "te_left_pct": _r(_mean(_vals(s["te_left"], a, b)), 1),
        "te_right_pct": _r(_mean(_vals(s["te_right"], a, b)), 1),
        "ps_left_pct": _r(_mean(_vals(s["ps_left"], a, b)), 1),
        "ps_right_pct": _r(_mean(_vals(s["ps_right"], a, b)), 1),
        "avg_temp_c": _r(_mean(temp), 1),
    }
    return {k: v for k, v in out.items() if v is not None}


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _summary_fields(m: dict[str, Any]) -> dict[str, Any]:
    """Fields shared by FIT session and lap messages."""
    left = _left_pct(m.get("left_right_balance"), hundredths=True)
    dist, t_timer, speed = m.get("total_distance"), m.get("total_timer_time"), m.get("enhanced_avg_speed") or m.get("avg_speed")
    out = {
        "timer_s": _r(t_timer),
        "elapsed_s": _r(m.get("total_elapsed_time")),
        "distance_km": _r(dist / 1000, 2) if _is_num(dist) else None,
        "ascent_m": _r(m.get("total_ascent")),
        "descent_m": _r(m.get("total_descent")),
        "avg_speed_kmh": _r(speed * 3.6, 1) if _is_num(speed) else None,
        "avg_power_w": _r(m.get("avg_power")),
        "np_w": _r(m.get("normalized_power")),
        "max_power_w": _r(m.get("max_power")),
        "work_kj": _r(m["total_work"] / 1000) if _is_num(m.get("total_work")) else None,
        "avg_hr_bpm": _r(m.get("avg_heart_rate")),
        "max_hr_bpm": _r(m.get("max_heart_rate")),
        "avg_cadence_rpm": _r(m.get("avg_cadence")),
        "max_cadence_rpm": _r(m.get("max_cadence")),
        "left_pct": _r(left, 1),
        "right_pct": _r(100 - left, 1) if left is not None else None,
        "te_left_pct": _r(m.get("avg_left_torque_effectiveness"), 1),
        "te_right_pct": _r(m.get("avg_right_torque_effectiveness"), 1),
        "ps_left_pct": _r(m.get("avg_left_pedal_smoothness"), 1),
        "ps_right_pct": _r(m.get("avg_right_pedal_smoothness"), 1),
        "ps_combined_pct": _r(m.get("avg_combined_pedal_smoothness"), 1),
        "pco_left_mm": _r(m.get("avg_left_pco")),
        "pco_right_mm": _r(m.get("avg_right_pco")),
        "time_standing_s": _r(m.get("time_standing")),
        "avg_temp_c": _r(m.get("avg_temperature")),
        "min_temp_c": _r(m.get("min_temperature")),
        "max_temp_c": _r(m.get("max_temperature")),
        "calories_kcal": _r(m.get("total_calories")),
    }
    return {k: v for k, v in out.items() if v is not None}


def _fill_from_records(row: dict[str, Any], seg: dict[str, Any]) -> list[str]:
    """Add what the lap/session message lacks from the records; return what was added."""
    added = []
    for k in ("avg_power_w", "np_w", "max_power_w", "avg_hr_bpm", "max_hr_bpm", "avg_cadence_rpm",
              "left_pct", "right_pct", "te_left_pct", "te_right_pct", "ps_left_pct", "ps_right_pct",
              "avg_temp_c", "work_kj", "w_per_bpm", "vam_m_per_h"):
        if k not in row and k in seg:
            row[k] = seg[k]
            added.append(k)
    return added


def _devices(msgs: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, dict[str, Any]] = {}
    first_voltage: dict[str, float] = {}
    for m in msgs:
        key = str(m.get("device_index"))
        slot = merged.setdefault(key, {})
        if _is_num(m.get("battery_voltage")):
            first_voltage.setdefault(key, float(m["battery_voltage"]))
        for k, v in m.items():
            if v is not None and k != "timestamp":
                slot[k] = v          # later messages win: battery state at the end of the ride
    head, power, sensors, internal = None, None, [], []
    for key, d in merged.items():
        source = d.get("source_type")
        kind = d.get("antplus_device_type") or d.get("ble_device_type") or d.get("local_device_type")
        raw_type = d.get("device_type")
        if kind is None and source != "local" and _is_num(raw_type) and key not in ("creator", "0"):
            kind = _ANTPLUS_TYPES.get(int(raw_type))     # old Edges: number only, no source_type
            if kind and source is None:
                source = "antplus"
        product = d.get("product_name") or d.get("garmin_product") or d.get("favero_product") or d.get("product")
        op = d.get("cum_operating_time")
        if kind is None and source == "ant" and d.get("manufacturer") in ("shimano", "sram", "campagnolo_srl"):
            kind = "electronic_shifting"
        # Newer Edges store the full ANT channel id in (undocumented) field 24:
        # bits 0-15 device number, 16-23 device type, 28-31 the number's high bits.
        ant_number = d.get("ant_device_number")
        composite = d.get(24)
        if ant_number is None and _is_num(composite) and _is_num(raw_type) \
                and (int(composite) >> 16) & 0xFF == int(raw_type):
            ant_number = (int(composite) & 0xFFFF) | (((int(composite) >> 28) & 0xF) << 16)
        v_end, v_start = d.get("battery_voltage"), first_voltage.get(key)
        entry = {
            "type": (kind if not _is_num(kind) else f"type_{int(kind)}") if kind is not None else None,
            "manufacturer": d.get("manufacturer") if d.get("manufacturer") not in (0, "0") else None,
            "product": product if product not in (0, "0") else None,
            "serial_number": d.get("serial_number"),
            "ant_device_number": ant_number,
            "connection": source,
            "software_version": d.get("software_version") or None,
            "hardware_version": d.get("hardware_version"),
            "battery_status": d.get("battery_status"),
            "battery_voltage_start_v": _r(v_start, 2) if _is_num(v_end) and v_start != v_end else None,
            "battery_voltage_v": _r(v_end, 2),
            "battery_level_pct": _r(d.get("battery_level")),
            "operating_time_h": _r(op / 3600, 1) if _is_num(op) else None,
        }
        entry = {k: v for k, v in entry.items() if v is not None}
        if key in ("creator", "0"):
            entry.pop("type", None)
            entry.pop("connection", None)
            head = entry
        elif source == "local" or source is None:
            if entry.get("type"):
                internal.append(str(entry["type"]))
        elif entry.get("type") in ("bike_power", "fitness_equipment") and power is None:
            power = entry
        elif len(entry) > 2:
            sensors.append(entry)
    return {
        "head_unit": head,
        "power_source": power,
        "other_sensors": sensors or None,
        "head_unit_internal": sorted(set(internal)) or None,
    }


def _bands(s: dict[str, list[float | None]], key: str, bounds: tuple[int, ...], unit: str) -> list[dict[str, Any]]:
    rows = []
    for i, lo in enumerate(bounds):
        hi = bounds[i + 1] if i + 1 < len(bounds) else None
        num = den = 0.0
        secs = 0
        for p, left, x in zip(s["power"], s["left"], s[key]):
            if p is None or left is None or x is None or p <= 0:
                continue
            if x >= lo and (hi is None or x < hi) and (key != "cadence" or x > 0):
                num += p * left
                den += p
                secs += 1
        if secs >= 30:
            label = f"{lo}-{hi}{unit}" if hi is not None else f">{lo}{unit}"
            rows.append({"band": label, "time_min": _r(secs / 60, 1), "left_pct": _r(num / den, 1)})
    return rows


# Assumptions for estimating climbing power from speed and gradient.
_BIKE_AND_KIT_KG = 9.0
_CRR, _CDA_M2, _AIR_KG_M3, _DRIVETRAIN = 0.005, 0.40, 1.2, 0.975


def _climb_estimate(row: dict[str, Any], rider_kg: float | None) -> dict[str, Any] | None:
    """Power needed to ride a climb, from physics: weight x climbing rate,
    plus rolling and air resistance. On gradients over ~4 % gravity is most
    of it, so the result is good to about +/-7 % (bike weight, wind,
    drafting) without using the power meter at all."""
    t, dist, up = row.get("timer_s"), row.get("distance_km"), row.get("ascent_m")
    if not (rider_kg and _is_num(t) and _is_num(dist) and _is_num(up)) or t < 300 or up < 80 or dist <= 0:
        return None
    grade = up / (dist * 1000)
    if grade < 0.035 or (row.get("descent_m") or 0) > up * 0.1:
        return None
    mass = rider_kg + _BIKE_AND_KIT_KG
    v = dist * 1000 / t
    watts = (mass * 9.81 * up / t + _CRR * mass * 9.81 * v + 0.5 * _AIR_KG_M3 * _CDA_M2 * v ** 3) / _DRIVETRAIN
    out = {"lap": row.get("lap"), "distance_km": dist, "ascent_m": up, "grade_pct": _r(grade * 100, 1),
           "timer_s": t, "vam_m_per_h": _r(up / t * 3600), "avg_hr_bpm": row.get("avg_hr_bpm"),
           "meter_avg_power_w": row.get("avg_power_w"), "est_power_from_climbing_w": _r(watts)}
    if _is_num(row.get("avg_power_w")):
        out["meter_vs_estimate_pct"] = _r((row["avg_power_w"] / watts - 1) * 100, 1)
    return out


def _parse_windows(spec: str) -> list[tuple[int, int]]:
    """"32-51, 1:35:00-1:53:00" -> [(1920, 3060), (5700, 6780)] (plain numbers are minutes)."""
    def to_s(tok: str) -> int:
        tok = tok.strip()
        if ":" in tok:
            parts = [float(x) for x in tok.split(":")]
            while len(parts) < 3:
                parts.insert(0, 0.0)
            return int(parts[0] * 3600 + parts[1] * 60 + parts[2])
        return int(float(tok) * 60)

    out = []
    for chunk in (spec or "").replace(";", ",").split(","):
        if "-" not in chunk:
            continue
        a, b = chunk.split("-", 1)
        try:
            lo, hi = to_s(a), to_s(b)
        except ValueError:
            continue
        if hi > lo:
            out.append((lo, hi))
    return out[:12]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def analyze(
    messages: dict[str, list[dict[str, Any]]],
    *,
    laps: bool = True,
    timeline_min: int = 10,
    windows: str = "",
    utc_offset_s: int | None = None,
) -> dict[str, Any]:
    """Turn decoded FIT messages into a compact, unit-labelled ride report."""
    records = messages.get("record_mesgs") or []
    t0, s = _build_series(records)
    n = len(s["power"])
    if t0 is None or n == 0:
        return {"error": "the FIT file has no record messages"}
    single_side = _single_side(s)

    # Local time: FIT stores UTC; the activity message carries the local clock.
    if utc_offset_s is None:
        for act in messages.get("activity_mesgs") or []:
            ts, local = _dt(act.get("timestamp")), _dt(act.get("local_timestamp"))
            if ts and local:
                utc_offset_s = int(round((local - ts).total_seconds() / 900.0)) * 900
                break
    if utc_offset_s is not None and abs(utc_offset_s) >= 86400:
        utc_offset_s = None
    tz = timezone(timedelta(seconds=utc_offset_s)) if utc_offset_s is not None else None

    def clock(ts: datetime | None) -> str | None:
        if ts is None:
            return None
        return ts.astimezone(tz).strftime("%H:%M:%S") if tz else ts.strftime("%H:%M:%S") + "Z"

    def offset(ts: Any) -> int | None:
        d = _dt(ts)
        return int((d - t0).total_seconds()) if d else None

    out: dict[str, Any] = {
        "analysis_version": ANALYSIS_VERSION,
        "start_local" if tz else "start_utc": t0.astimezone(tz).isoformat(timespec="seconds") if tz else t0.isoformat(timespec="seconds"),
        "record_count": len(records),
    }

    # --- Session -----------------------------------------------------------
    sessions = messages.get("session_mesgs") or []
    sess = max(sessions, key=lambda m: m.get("total_timer_time") or 0) if sessions else {}
    session = {"sport": sess.get("sport"), "sub_sport": sess.get("sub_sport"), **_summary_fields(sess)}
    whole = _segment(s, 0, n)
    session["from_records"] = _fill_from_records(session, whole) or None
    profile = (messages.get("user_profile_mesgs") or [{}])[0]
    targets = (messages.get("zones_target_mesgs") or [{}])[0]
    ftp = sess.get("threshold_power") or targets.get("functional_threshold_power")
    weight = profile.get("weight") if _is_num(profile.get("weight")) and 30 < profile["weight"] < 200 else None
    session["ftp_setting_w"] = _r(ftp)
    session["rider_weight_setting_kg"] = _r(weight, 1)
    session["max_hr_setting_bpm"] = _r(targets.get("max_heart_rate"))
    session["threshold_hr_setting_bpm"] = _r(targets.get("threshold_heart_rate"))
    session["tss"] = _r(sess.get("training_stress_score"), 1)
    session["intensity_factor"] = _r(sess.get("intensity_factor"), 2)
    if not session.get("min_temp_c") and whole.get("avg_temp_c") is not None:
        temps = _vals(s["temp"], 0, n)
        session["min_temp_c"], session["max_temp_c"] = _r(min(temps)), _r(max(temps))
    out["session"] = {k: v for k, v in session.items() if v is not None}

    # --- Power: bests, zones, data quality --------------------------------
    power = _vals(s["power"], 0, n)
    if power:
        prefix = [0.0]
        for p in power:
            prefix.append(prefix[-1] + p)
        bests = {}
        for d in _BEST_DURATIONS_S:
            if len(power) >= d:
                best = max(prefix[i + d] - prefix[i] for i in range(len(power) - d + 1)) / d
                label = f"{d}s" if d < 60 else f"{d // 60}min"
                bests[f"best_{label}_w"] = _r(best)
        if weight:
            for k in ("best_5min_w", "best_20min_w", "best_60min_w"):
                if k in bests:
                    bests[k.replace("_w", "_w_per_kg")] = _r(bests[k] / weight, 2)
        zones = None
        if _is_num(ftp) and ftp > 0:
            counts = [0] * 7
            for p in power:
                pct = p / ftp * 100
                counts[next((i for i, up in enumerate(_COGGAN_UPPER_PCT) if pct <= up), 6)] += 1
            zones = {f"z{i + 1}_min": _r(c / 60, 1) for i, c in enumerate(counts)}
        recorded = len(_vals(s["recorded"], 0, n))
        out["power"] = {
            **bests,
            "coggan_zones_from_ftp_setting": zones,
            "quality": {
                "recorded_s": recorded,
                "power_missing_s": sum(1 for r, p in zip(s["recorded"], s["power"]) if r and p is None),
                "zero_power_while_pedaling_s": sum(
                    1 for p, c in zip(s["power"], s["cadence"]) if p == 0 and c is not None and c >= 40),
                "spikes_over_1500w_s": sum(1 for p in power if p > 1500),
                "balance_coverage_pct": _r(
                    sum(1 for p, v in zip(s["power"], s["left"]) if p and v is not None)
                    / max(1, sum(1 for p in power if p > 0)) * 100),
            },
        }

    # --- Left/right balance ------------------------------------------------
    if any(v is not None for v in s["left"]):
        out["balance"] = {
            "left_pct": whole.get("left_pct"),
            "right_pct": whole.get("right_pct"),
            "by_power_band": _bands(s, "power", _POWER_BANDS_W, "W"),
            "by_cadence_band": _bands(s, "cadence", _CADENCE_BANDS_RPM, "rpm"),
            "note": "left_pct is power-weighted (share of the work). A healthy dual-sided "
                    "meter usually sits within 45-55 and stays stable across bands.",
        }
    else:
        raw = [r.get("left_right_balance") for r in records[:2000] if r.get("left_right_balance") is not None]
        out["balance"] = {
            "left_pct": None,
            "pedalling_data_from": f"{single_side} side only" if single_side else None,
            "note": ("the meter sent NO left/right balance, and torque effectiveness / pedal "
                     f"smoothness only for the {single_side} side (the other side is a constant 0). "
                     "That is how a single-sided meter reports: one leg measured, then doubled. "
                     "For a dual-sided meter it points to the other side not being linked or not "
                     "transmitting; check it in the manufacturer's app.") if single_side else
                    "no left/right balance in the records (single-sided meter or trainer)",
            "raw_sample": raw[:8] or None,
        }
        out["balance"] = {k: v for k, v in out["balance"].items() if v is not None}

    # --- Laps --------------------------------------------------------------
    lap_msgs = messages.get("lap_mesgs") or []
    if laps and lap_msgs:
        rows = []
        for i, lap in enumerate(lap_msgs, start=1):
            a = offset(lap.get("start_time"))
            b = offset(lap.get("timestamp"))
            if a is None:
                continue
            if b is None or b <= a:
                b = a + int(lap.get("total_elapsed_time") or 0)
            row = {"lap": i, "start_elapsed": _hms(a), "start_clock": clock(_dt(lap.get("start_time"))),
                   "trigger": lap.get("lap_trigger"), **_summary_fields(lap)}
            _fill_from_records(row, _segment(s, a, b))
            rows.append({k: v for k, v in row.items() if v is not None})
        out["lap_count"] = len(rows)
        out["laps"] = rows[:80]
        climbs = [c for c in (_climb_estimate(r, weight) for r in rows) if c]
        if climbs:
            groups: list[list[dict[str, Any]]] = []
            for c in climbs:
                for grp in groups:
                    ref = grp[0]
                    if abs(c["distance_km"] / ref["distance_km"] - 1) <= 0.04 and abs(c["ascent_m"] / ref["ascent_m"] - 1) <= 0.06:
                        grp.append(c)
                        break
                else:
                    groups.append([c])
            repeats = []
            for grp in groups:
                watts = [c["meter_avg_power_w"] for c in grp if _is_num(c.get("meter_avg_power_w"))]
                if len(grp) > 1 and len(watts) > 1:
                    repeats.append({
                        "laps": [c["lap"] for c in grp],
                        "timer_s": [c["timer_s"] for c in grp],
                        "avg_hr_bpm": [c.get("avg_hr_bpm") for c in grp],
                        "meter_avg_power_w": watts,
                        "meter_spread_pct": _r((max(watts) / min(watts) - 1) * 100, 1),
                        "time_spread_pct": _r((max(c["timer_s"] for c in grp) / min(c["timer_s"] for c in grp) - 1) * 100, 1),
                    })
            out["climbs"] = {
                "assumptions": f"rider {weight:g} kg (device setting) + {_BIKE_AND_KIT_KG:g} kg bike and kit, "
                               f"Crr {_CRR}, CdA {_CDA_M2} m2, no wind; estimate good to about +/-7 %",
                "laps": climbs,
                "same_climb_repeated": repeats or None,
            }
    else:
        out["lap_count"] = len(lap_msgs)

    # --- Sensors -----------------------------------------------------------
    out["devices"] = _devices(messages.get("device_info_mesgs") or [])

    # --- Events: calibration, pauses, gear shifts -------------------------
    events = messages.get("event_mesgs") or []
    counts: dict[str, int] = {}
    calibrations, stops = [], []
    for e in events:
        name = str(e.get("event"))
        counts[name] = counts.get(name, 0) + 1
        at = offset(e.get("timestamp"))
        if name == "calibration":
            row = {"at_elapsed": _hms(at), "at_clock": clock(_dt(e.get("timestamp")))}
            row.update({k: v for k, v in e.items() if k not in ("timestamp", "event") and v is not None})
            if at is not None:
                before, after = _segment(s, at - 600, at), _segment(s, at + 30, at + 630)
                keys = ("avg_power_w", "avg_hr_bpm", "w_per_bpm", "left_pct", "avg_temp_c")
                row["10min_before"] = {k: before[k] for k in keys if k in before} or None
                row["10min_after"] = {k: after[k] for k in keys if k in after} or None
            calibrations.append(row)
        elif name == "timer" and at is not None:
            stops.append((at, str(e.get("event_type"))))
    paused = 0
    last_stop = None
    for at, kind in sorted(stops):
        if kind.startswith("stop"):
            last_stop = at
        elif kind == "start" and last_stop is not None:
            paused += at - last_stop
            last_stop = None
    out["events"] = {
        "counts": counts or None,
        "calibrations": calibrations,
        "paused_s": paused,
        "note": None if calibrations else
        "no calibration event in this file (a zero offset done before pressing start, or from "
        "the sensor's own app, is not recorded in the activity)",
    }
    out["events"] = {k: v for k, v in out["events"].items() if v is not None}
    out["file_messages"] = {k.replace("_mesgs", ""): len(v) for k, v in messages.items()
                            if k not in ("record_mesgs",)}

    # --- Timeline: is the meter drifting with time or temperature? ---------
    step = max(1, min(int(timeline_min), 60)) * 60
    if n > step:
        tl: dict[str, list[Any]] = {"t": [], "avg_power_w": [], "avg_hr_bpm": [], "avg_cadence_rpm": [],
                                    "left_pct": [], "avg_temp_c": []}
        for a in range(0, n, step):
            seg = _segment(s, a, a + step)
            if seg.get("recorded_s", 0) < 30:
                continue
            tl["t"].append(_hms(a))
            for k in list(tl)[1:]:
                tl[k].append(seg.get(k))
        out["timeline"] = {"bucket_min": step // 60, **{k: v for k, v in tl.items() if any(x is not None for x in v)}}

    # --- Custom windows (e.g. the same climb ridden twice) -----------------
    wins = _parse_windows(windows)
    if wins:
        out["windows"] = [{"from_elapsed": _hms(a), "to_elapsed": _hms(b), **_segment(s, a, b)} for a, b in wins]

    return out
