from bisect import bisect_left, bisect_right
from collections import deque
from csv import writer
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from operator import attrgetter
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True, slots=True)
class Point:
    time: float
    watts: float
    segment: int
    volts: float | None = None
    amps: float | None = None


@dataclass(frozen=True, slots=True)
class Average:
    watts: float | None
    seconds: float
    samples: int


@dataclass(frozen=True, slots=True)
class RangeSummary:
    volts: float | None
    amps: float | None
    peak_watts: float | None
    average: Average


_BLOCK = 32
_TIME = attrgetter("time")


class _Block:
    """Cached statistics for 32 sample intervals, including both endpoints."""

    def __init__(self, rows):
        self.first, self.last = rows[0], rows[-1]
        self.summary = PowerHistory.summarize(rows, self.first.time, self.last.time)
        self.extrema = None
        if (self.first.segment == self.last.segment
                and all(p.volts is not None and p.amps is not None for p in rows)):
            # The endpoint is the next block's first sample.
            interior = rows[:-1]
            keep = {self.first, interior[-1]}
            for field in ("volts", "amps", "watts"):
                key = attrgetter(field)
                keep.update((min(interior, key=key), max(interior, key=key)))
            self.extrema = tuple(sorted(keep, key=_TIME))


class HistoryWindow(list):
    """Raw samples for hover/zoom, with shared immutable blocks for live views."""

    def __init__(self, rows, start, end, offset, cache):
        super().__init__(rows)
        self.start, self.end = start, end
        # Keep at least the left clipping neighbor in the uncached head.
        self.head = 1 + (-offset - 1) % _BLOCK
        self.blocks = []
        for i in range(self.head, len(self) - _BLOCK, _BLOCK):
            key = id(self[i])
            block = cache.get(key)
            if block is None:
                block = cache[key] = _Block(self[i:i + _BLOCK + 1])
            self.blocks.append(block)
        self.tail = self.head + len(self.blocks) * _BLOCK

    def summarize(self, start, end):
        left = bisect_left(self, start, key=_TIME)
        right = bisect_right(self, end, key=_TIME)
        # Use only whole blocks between the selected timestamps. Include a
        # neighbor on each side for interpolation at fractional boundaries.
        first = max(0, (left - self.head + _BLOCK - 1) // _BLOCK)
        stop = min(len(self.blocks), (right - 1 - self.head) // _BLOCK)
        before = max(0, left - 1)
        if first >= stop:
            return PowerHistory.summarize(self[before:right + 1], start, end)
        # Adjacent ranges overlap by one sample, never by a time interval.
        parts = [PowerHistory.summarize(self[before:self.head + first * _BLOCK + 1], start, end),
                 PowerHistory.summarize(self[self.head + stop * _BLOCK:right + 1], start, end)]
        parts.extend(block.summary for block in self.blocks[first:stop])
        seconds = sum(part.average.seconds for part in parts)
        energy = sum((part.average.watts or 0.0) * part.average.seconds for part in parts)

        def peak(field):
            return max((v for part in parts if (v := getattr(part, field)) is not None), default=None)

        return RangeSummary(peak("volts"), peak("amps"), peak("peak_watts"),
                            Average(energy / seconds if seconds else None, seconds, right - left))

    def plot_points(self, width):
        if len(self) < width * _BLOCK:
            return self
        scale = width / (self.end - self.start)
        rows = self[:self.head]
        for i, block in enumerate(self.blocks):
            # Never reduce across a pixel boundary, a missing value or a gap.
            if (block.extrema and int((block.first.time - self.start) * scale)
                    == int((block.last.time - self.start) * scale)):
                rows.extend(block.extrema)
            else:
                index = self.head + i * _BLOCK
                rows.extend(self[index:index + _BLOCK])
        rows.extend(self[self.tail:])
        return rows


class PowerHistory:
    retention = 2 * 60 * 60
    max_gap = 6.0

    def __init__(self):
        self.points = deque()
        self.clear()

    def pause(self):
        if self.active:
            self.segment += 1
        self.last_sample = None
        self.active = False

    def clear(self):
        self.points.clear()
        self._blocks = {}
        self._offset = 0
        self.started_at = None
        self.segment = 0
        self.last_sample = None
        self.active = False
        self.reset_on_enable = False

    def window_end(self, now):
        if self.points:
            last = self.points[-1].time
            return max(last, now) if self.active else last
        return now

    def record(self, state, now, streamed=True, *, period_ms=500):
        measured = state.get("measured", {})
        enabled = state.get("applied", {}).get("enabled") if measured.get("fresh") else None
        if enabled is not True:
            if enabled is False:
                self.reset_on_enable = True
            self.pause()
            return
        if self.reset_on_enable:
            self.clear()
        # The first confirmed readback can supply the opening measurement.
        if not streamed and self.started_at is not None:
            return

        sample = measured.get("sampled_ms")
        power = measured.get("power_mW")
        if sample is None or power is None:
            self.pause()
            return
        age = ((state["uptime_ms"] - sample) & 0xFFFFFFFF) / 1000
        if age >= 1:
            self.pause()
            return
        if sample == self.last_sample:
            return
        timestamp = now - age
        # Arrival jitter belongs to the transport. Anchor each segment to the
        # host clock once, then use the SX sample clock, including uint32 wrap.
        if self.active and self.points and self.last_sample is not None:
            elapsed_ms = (sample - self.last_sample) & 0xFFFFFFFF
            if elapsed_ms > min(self.max_gap * 1000, max(100, period_ms * 1.8)):
                self.segment += 1
            else:
                timestamp = self.points[-1].time + elapsed_ms / 1000
        if self.points:
            timestamp = max(timestamp, self.points[-1].time + 0.001)
        if self.started_at is None:
            self.started_at = timestamp
        self.active = True
        self.last_sample = sample
        millivolts = measured.get("voltage_mV")
        milliamps = measured.get("current_mA")
        self.points.append(Point(
            timestamp, power / 1000, self.segment,
            None if millivolts is None else millivolts / 1000,
            None if milliamps is None else milliamps / 1000,
        ))
        while self.points and timestamp - self.points[0].time > self.retention + self.max_gap:
            self._blocks.pop(id(self.points.popleft()), None)
            self._offset += 1

    def window(self, start, end):
        points = list(self.points)
        first = bisect_left(points, start, key=_TIME)
        stop = bisect_right(points, end, key=_TIME)
        if first >= stop:
            return []
        first = max(0, first - 1)
        rows = points if first == 0 and stop == len(points) else points[first:stop]
        if len(rows) < 512:
            return rows
        return HistoryWindow(rows, start, end, self._offset + first, self._blocks)

    def sample_rate(self, end):
        if not self.active or len(self.points) < 2:
            return None
        newest = self.points[-1]
        oldest = newest
        count = 0
        for point in reversed(self.points):
            if point.time < end - 5 or point.segment != newest.segment:
                break
            oldest = point
            count += 1
        span = newest.time - oldest.time
        return (count - 1) / span if span >= 0.5 else None

    @staticmethod
    def average(points, start, end):
        integral = coverage = 0.0
        for left, right in pairwise(points):
            length = right.time - left.time
            if left.segment != right.segment or not 0 < length <= PowerHistory.max_gap:
                continue
            a, b = max(start, left.time), min(end, right.time)
            if a >= b:
                continue
            slope = (right.watts - left.watts) / length
            start_watts = left.watts + slope * (a - left.time)
            end_watts = left.watts + slope * (b - left.time)
            integral += (start_watts + end_watts) * (b - a) / 2
            coverage += b - a
        return Average(
            integral / coverage if coverage else None,
            coverage,
            sum(start <= p.time <= end for p in points),
        )


    @staticmethod
    def summarize(points, start, end):
        if isinstance(points, HistoryWindow):
            return points.summarize(start, end)
        volts = amps = peak_watts = None
        for point in points:
            if not start <= point.time <= end:
                continue
            if point.volts is not None and (volts is None or point.volts > volts):
                volts = point.volts
            if point.amps is not None and (amps is None or point.amps > amps):
                amps = point.amps
            if peak_watts is None or point.watts > peak_watts:
                peak_watts = point.watts
        return RangeSummary(volts, amps, peak_watts, PowerHistory.average(points, start, end))


def save_csv(filename, points, wall_time_offset):
    path = Path(filename)
    temporary = None
    coverage = 0.0
    last = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8-sig", newline="", dir=path.parent,
                                suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            rows = writer(output)
            rows.writerow(("本地时间", "电压 (V)", "电流 (A)", "功率 (W)", "曲线段"))
            for point in points:
                if (last is not None and point.segment == last.segment
                        and 0 < point.time - last.time <= PowerHistory.max_gap):
                    coverage += point.time - last.time
                last = point
                timestamp = datetime.fromtimestamp(point.time + wall_time_offset)
                rows.writerow((timestamp.isoformat(sep=" ", timespec="milliseconds"),
                               point.volts, point.amps, point.watts, point.segment + 1))
        temporary.replace(path)
        return coverage
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def normalize_measurements(measured, info):
    if (("sx_model_raw" in info or "sx_version_raw" in info)
            and (info.get("sx_model_raw") is None or info.get("sx_version_raw") is None)):
        # The first get_info may precede the first successful SX query.
        # Keep voltage and output status, but don't plot unscaled counts.
        return {**measured, "current_mA": None, "power_mW": None}
    if (info.get("sx_model_raw"), info.get("sx_version_raw")) != (4008, 100):
        return measured
    # The firmware reports IOUT and POWER using 10 mA and 100 mW per count.
    # This SX150C revision uses 1 mA and 10 mW per count for these readings.
    corrected = measured.copy()
    for field in ("current_mA", "power_mW"):
        value = measured.get(field)
        if value is not None:
            corrected[field] = value // 10
    return corrected
