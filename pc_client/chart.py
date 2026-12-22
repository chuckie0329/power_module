import math
import time
from bisect import bisect_left, bisect_right
from datetime import datetime
from itertools import groupby
from operator import attrgetter
from threading import Thread

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from pc_client.history import HistoryWindow, PowerHistory, save_csv


SERIES = (
    ("volts", "电压", "V", "#2364b3", 2, 0.5),
    ("amps", "电流", "A", "#8b4a9e", 3, 0.05),
    ("watts", "功耗", "W", "#097b70", 2, 0.5),
)
CENTER = Qt.AlignmentFlag.AlignCenter
AXIS_LABEL_WIDTH = 54
AXIS_TICK_WIDTH = 32
AXIS_TICK_ALIGN = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
MUTED = QColor("#586d80")


class OutputChart(QWidget):
    selection_started = Signal()
    selection_changed = Signal(float, float)
    selection_cancelled = Signal()
    zoom_requested = Signal(float, float)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(365, 205)
        self.setMouseTracking(True)
        self.setAccessibleName("输出电压、电流和功耗曲线")
        self.setToolTip("滚轮以光标位置缩放时间轴；按住左键横向拖动可框选统计。")
        self.points = []
        self.start = self.end = 0.0
        self.wall_offset = 0.0
        self.field = None
        self.selection = self.anchor = self.cursor = self.hover = None
        self._cached_plot = None

    def set_data(self, points, start, end, field, wall_offset):
        self.points, self.start, self.end = points, start, end
        self.field, self.wall_offset = field, wall_offset
        self._cached_plot = None
        self.update()

    def set_selection(self, selection):
        self.selection = selection
        self.update()

    def plot_rect(self):
        return QRectF(self.rect()).adjusted(AXIS_LABEL_WIDTH + AXIS_TICK_WIDTH + 5, 22, -42, -29)

    def time_at(self, x):
        bounds = self.plot_rect()
        fraction = min(1.0, max(0.0, (x - bounds.left()) / bounds.width()))
        return self.start + fraction * (self.end - self.start)

    def series_rect(self, bounds, axis):
        if self.field is not None:
            return bounds
        gap = 10
        height = (bounds.height() - 2 * gap) / len(SERIES)
        return QRectF(bounds.left(), bounds.top() + axis * (height + gap), bounds.width(), height)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        steps = delta / 120 if delta else event.pixelDelta().y() / 60
        if (not steps or not self.points or self.anchor is not None
                or not self.plot_rect().contains(event.position()) or self.start >= self.end):
            event.ignore()
            return
        self.hover = event.position()
        self.zoom_requested.emit(self.time_at(event.position().x()), min(20.0, max(-20.0, steps)))
        event.accept()

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton and self.points
                and self.start < self.end and self.plot_rect().contains(event.position())):
            self.hover = None
            self.anchor = self.cursor = event.position().x()
            self.selection_started.emit()
            self.update()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.anchor is not None:
            self.cursor = event.position().x()
        else:
            self.hover = event.position()
        self.update()

    def leaveEvent(self, _event):
        self.hover = None
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self.anchor is None:
            super().mouseReleaseEvent(event)
            return
        anchor, x = self.anchor, event.position().x()
        self.anchor = self.cursor = None
        start, end = sorted((self.time_at(anchor), self.time_at(x)))
        if abs(x - anchor) >= 4 and start < end:
            self.selection_changed.emit(start, end)
        else:
            self.selection_cancelled.emit()
        self.update()
        event.accept()

    def abandon_drag(self):
        self.anchor = self.cursor = None
        self.update()

    def paintEvent(self, _event):
        bounds = self.plot_rect()
        if bounds.width() < 50 or self.start >= self.end:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = self.prepare_plot(bounds.width())
        span = self.end - self.start

        def x_at(t):
            return bounds.left() + (t - self.start) / span * bounds.width()

        painter.setFont(QFont("Microsoft YaHei UI", 8))
        grid = QPen(QColor("#deebf2"), 1)
        for index in range(5):
            x = bounds.left() + index * bounds.width() / 4
            painter.setPen(grid)
            painter.drawLine(QPointF(x, bounds.top()), QPointF(x, bounds.bottom()))
            painter.setPen(MUTED)
            instant = datetime.fromtimestamp(self.wall_offset + self.start + index * span / 4)
            label = instant.strftime("%H:%M:%S")
            if span < 10:
                label += f".{instant.microsecond // 100000}"
            painter.drawText(QRectF(x - 41, bounds.bottom() + 4, 82, 19), CENTER, label)

        for axis, (spec, tick, segments) in plot.items():
            field, name, unit, color, _, _ = spec
            color = QColor(color)
            lane = self.series_rect(bounds, axis)
            painter.setPen(color)
            painter.drawText(QRectF(0, lane.center().y() - 9, AXIS_LABEL_WIDTH, 18),
                             CENTER, f"{name} ({unit})")
            for index in (0, 2, 4):
                y = lane.bottom() - lane.height() * index / 4
                painter.setPen(grid)
                painter.drawLine(QPointF(lane.left(), y), QPointF(lane.right(), y))
                painter.setPen(color)
                painter.drawText(QRectF(AXIS_LABEL_WIDTH, y - 8, AXIS_TICK_WIDTH, 16),
                                 AXIS_TICK_ALIGN, f"{tick * index:g}")
            painter.save()
            painter.setClipRect(lane.adjusted(-1, -1, 1, 1))
            stroke = QPen(color, 1.8)
            for points in segments:
                coords = (QPointF(x_at(p.time), lane.bottom() - getattr(p, field) / (4 * tick)
                                  * lane.height()) for p in points)
                first = next(coords)
                path = QPainterPath(first)
                last = first
                for last in coords:
                    path.lineTo(last)
                # strokePath never fills the polygon between the first and last samples.
                # drawPath would implicitly close and fill an open path when a brush is active.
                painter.strokePath(path, stroke)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(last, 2, 2)
            painter.restore()

        if not any(segment[-1].time >= self.start and segment[0].time <= self.end
                   for _, _, segments in plot.values() for segment in segments):
            painter.setPen(MUTED)
            painter.drawText(bounds, CENTER, "暂无有效读数" if self.points else "开启输出后开始记录")
        region = self.selection
        if self.anchor is not None:
            region = sorted((self.time_at(self.anchor), self.time_at(self.cursor)))
        if region is not None:
            a, b = map(x_at, region)
            painter.fillRect(QRectF(a, bounds.top(), b - a, bounds.height()), QColor(35, 100, 179, 44))
            painter.setPen(QPen(QColor("#2364b3"), 1, Qt.PenStyle.DashLine))
            for x in (a, b):
                painter.drawLine(QPointF(x, bounds.top()), QPointF(x, bounds.bottom()))
        if self.anchor is None and self.hover is not None and bounds.contains(self.hover):
            self.draw_hover(painter, bounds, x_at)

    def draw_hover(self, painter, bounds, x_at):
        at = self.time_at(self.hover.x())
        index = bisect_left(self.points, at, key=attrgetter("time"))
        candidates = (p for p in self.points[max(0, index - 1):index + 1] if self.start <= p.time <= self.end)
        point = min(candidates, key=lambda p: abs(p.time - at), default=None)
        if point is None or abs(x_at(point.time) - self.hover.x()) > 24:
            return
        x = x_at(point.time)
        painter.setPen(QPen(QColor("#9badbd"), 1, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(x, bounds.top()), QPointF(x, bounds.bottom()))
        text = "   ".join(f"{getattr(point, field):.{digits}f} {unit}"
                          for field, _, unit, _, digits, _ in SERIES
                          if self.field in (None, field) and getattr(point, field) is not None)
        if not text:
            return
        width = painter.fontMetrics().horizontalAdvance(text) + 16
        left = max(bounds.left() + 2, min(x + 8, bounds.right() - width - 2))
        box = QRectF(left, bounds.top() + 5, width, 21)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#143b51"))
        painter.drawRoundedRect(box, 4, 4)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(box, CENTER, text)

    def prepare_plot(self, width):
        if self._cached_plot is not None and self._cached_plot[0] == width:
            return self._cached_plot[1]
        plot = {}
        rows = self.points.plot_points(width) if isinstance(self.points, HistoryWindow) else self.points
        for axis, spec in enumerate(SERIES):
            field, _, _, _, _, minimum_tick = spec
            if self.field is not None and self.field != field:
                continue
            value = attrgetter(field)
            segments = []
            for (_, missing), group in groupby(rows, key=lambda p: (p.segment, value(p) is None)):
                if not missing:
                    points = list(group)
                    if len(points) > 2 * width:
                        points = self.points_for_pixels(points, width, value)
                    segments.append(points)
            peak = max((value(point) for segment in segments for point in segment), default=0)
            tick = next((step for step in (0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 25, 50)
                         if step >= minimum_tick and 4 * step >= peak), math.ceil(peak / 4))
            plot[axis] = spec, tick, segments
        self._cached_plot = width, plot
        return plot

    def points_for_pixels(self, points, width, value):
        scale = width / (self.end - self.start)
        plotted = []
        for _, bucket in groupby(points, key=lambda p: math.floor((p.time - self.start) * scale)):
            column = list(bucket)
            if len(column) > 4:
                lowest, highest = min(column, key=value), max(column, key=value)
                column = sorted({column[0], lowest, highest, column[-1]}, key=attrgetter("time"))
            plotted.extend(column)
        return plotted


class _CsvExport(QObject):
    done = Signal(str, int, float, str)

    def write(self, filename, points, wall_offset):
        try:
            coverage = save_csv(filename, points, wall_offset)
        except (OSError, ValueError, OverflowError) as error:
            self.done.emit(filename, 0, 0.0, str(error))
        else:
            self.done.emit(filename, len(points), coverage, "")


class HistoryPane(QWidget):
    history_cleared = Signal()

    def __init__(self, history, standalone=False, parent=None, sampling=None):
        super().__init__(parent)
        self.history = history
        self.dialog = None
        self._export = None
        self._displayed_view = None
        self.snapshot = self.live_frame = self.selection = self.zoom_window = None
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.setContentsMargins(0, 0, 0, 0)

        controls = QHBoxLayout()
        title = QLabel("输出曲线")
        title.setProperty("role", "section")
        controls.addWidget(title)
        controls.addStretch()
        if sampling is not None:
            caption = QLabel("采样频率")
            caption.setBuddy(sampling)
            controls.addWidget(caption)
            controls.addWidget(sampling)
        self.save_button = QPushButton("保存数据")
        self.save_button.clicked.connect(self.save_data)
        controls.addWidget(self.save_button)
        self.clear_button = QPushButton("清除曲线")
        self.clear_button.setToolTip("清空当前曲线和统计，不影响输出或已导出的文件")
        self.clear_button.clicked.connect(self.clear_data)
        controls.addWidget(self.clear_button)
        if not standalone:
            expand = QPushButton("独立窗口")
            expand.clicked.connect(self.open_window)
            controls.addWidget(expand)
        layout.addLayout(controls)

        self.view = QComboBox()
        self.view.setAccessibleName("曲线视图")
        self.view.addItem("全部曲线", None)
        for field, name, *_ in SERIES:
            self.view.addItem(f"{name}曲线", field)
        filters = QHBoxLayout()
        filters.addWidget(self.view)
        filters.addStretch()
        filters.addWidget(QLabel("最近"))
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 120)
        self.minutes.setValue(5)
        self.minutes.setSuffix(" 分钟")
        self.minutes.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.minutes.setKeyboardTracking(False)
        self.minutes.setToolTip("设定实时曲线显示的时间范围")
        self.minutes.valueChanged.connect(self.refresh)
        filters.addWidget(self.minutes)
        layout.addLayout(filters)
        body = QHBoxLayout()
        self.chart = OutputChart()
        body.addWidget(self.chart, 1)
        self.chart.selection_started.connect(self.freeze)
        self.chart.selection_changed.connect(self.select_range)
        self.chart.selection_cancelled.connect(self.cancel_drag)
        self.chart.zoom_requested.connect(self.zoom_at)
        stats = QVBoxLayout()
        stats.setSpacing(6)
        self.scope = QLabel("实时统计")
        self.scope.setProperty("role", "section")
        stats.addWidget(self.scope)
        self.range_text = QLabel()
        self.range_text.setProperty("role", "muted")
        self.range_text.setWordWrap(True)
        stats.addWidget(self.range_text)
        self.values = {}
        for key, name, color in (
            ("volts", "最大电压", SERIES[0][3]), ("amps", "最大电流", SERIES[1][3]),
            ("peak_watts", "最大功率", SERIES[2][3]), ("average_watts", "平均功率", SERIES[2][3]),
        ):
            label = QLabel(name)
            label.setStyleSheet(f"color: {color};")
            stats.addWidget(label)
            self.values[key] = QLabel("—")
            self.values[key].setProperty("role", "average")
            self.values[key].setAccessibleName(name)
            stats.addWidget(self.values[key])
        self.coverage = QLabel()
        self.coverage.setProperty("role", "muted")
        self.coverage.setWordWrap(True)
        self.coverage.setToolTip("有效时长不含断线或缺测；实际采样频率按最近 5 秒计算。")
        stats.addWidget(self.coverage)
        stats.addStretch()
        self.resume_button = QPushButton("恢复实时")
        self.resume_button.setEnabled(False)
        self.resume_button.clicked.connect(self.resume)
        stats.addWidget(self.resume_button)
        side = QWidget()
        side.setFixedWidth(142)
        side.setLayout(stats)
        body.addWidget(side)
        layout.addLayout(body, 1)
        self.view.currentIndexChanged.connect(self.refresh)

        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(500)
        self.refresh_timer.timeout.connect(self.refresh)
        self.refresh_timer.start()
        self.refresh()

    def zoom_at(self, anchor, steps):
        frame = self.snapshot if self.snapshot is not None else self.live_frame
        (earliest, latest, _, _), points, _ = frame
        if not points:
            return
        start, end = self.zoom_window or (earliest, latest)
        span = end - start
        length = min(latest - earliest, max(1.0, span * (0.8 ** steps)))
        if math.isclose(length, span, rel_tol=0, abs_tol=1e-6):
            return
        fraction = min(1.0, max(0.0, (anchor - start) / span))
        left = max(earliest, min(latest - length, anchor - fraction * length))
        self.freeze()
        self.zoom_window = (left, left + length)
        self.selection = None
        self.chart.set_selection(None)
        self.refresh()

    def freeze(self):
        if self.snapshot is None:
            self.snapshot = self.live_frame
            self.minutes.setEnabled(False)
            self.resume_button.setEnabled(True)

    def select_range(self, start, end):
        self.selection = (start, end)
        self.chart.set_selection(self.selection)
        self.refresh()

    def cancel_drag(self):
        if self.selection is None and self.zoom_window is None:
            self.resume()

    def resume(self):
        self.snapshot = self.selection = self.zoom_window = None
        self.chart.abandon_drag()
        self.chart.set_selection(None)
        self.minutes.setEnabled(True)
        self.resume_button.setEnabled(False)
        self.refresh()

    def clear_data(self):
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if QMessageBox.question(self, "清除输出曲线",
                                "清空当前记录和统计？不会影响电源输出或已导出的 CSV。",
                                yes | no, no) != yes:
            return
        self.reset_history()

    def reset_history(self):
        """Drop both panes' frozen frames when clearing or changing devices."""
        self.history.clear()
        self.resume()
        self.history_cleared.emit()

    def refresh(self):
        latest = self.history.points[-1] if self.history.points else None
        self.save_button.setEnabled(latest is not None and self._export is None)
        self.clear_button.setEnabled(latest is not None)
        if self.snapshot is None:
            observed = self.history.window_end(time.monotonic())
            duration = self.minutes.value() * 60
            start, end = observed - duration, observed
            if self.history.started_at is not None and start < self.history.started_at:
                start = self.history.started_at
                end = start + duration
            rate = self.history.sample_rate(observed)
            live_key = (start, end, latest, rate)
            if self.live_frame is None or live_key != self.live_frame[0]:
                self.live_frame = (live_key, self.history.window(start, end), time.time() - time.monotonic())
        frame = self.snapshot if self.snapshot is not None else self.live_frame
        (start, end, _, rate), points, wall_offset = frame
        field = self.view.currentData()
        previous = self._displayed_view
        if self.zoom_window is not None:
            start, end = self.zoom_window
        plot_changed = (previous is None or previous[0] is not frame
                        or previous[1:3] != (field, self.zoom_window))
        if not plot_changed and previous[3] == self.selection:
            return
        if self.zoom_window is not None:
            # Keep one neighbor on each side for line clipping and weighted averages.
            by_time = attrgetter("time")
            first = max(0, bisect_left(points, start, key=by_time) - 1)
            last = bisect_right(points, end, key=by_time) + 1
            points = points[first:last]
        if plot_changed:
            self.chart.set_data(points, start, end, field, wall_offset)
        self._displayed_view = (frame, field, self.zoom_window, self.selection)
        interval = 1500 if len(points) > 30000 else 500
        if self.refresh_timer.interval() != interval:
            self.refresh_timer.setInterval(interval)

        a, b = self.selection or (start, end)
        self.scope.setText("框选统计" if self.selection else "缩放统计" if self.zoom_window else "实时统计")
        time_label = "—"
        if points:
            precise = self.selection is not None or self.zoom_window is not None
            fmt = "%H:%M:%S.%f" if precise else "%H:%M:%S"
            labels = [datetime.fromtimestamp(wall_offset + t).strftime(fmt) for t in (a, b)]
            if precise:
                labels = [label[:-3] for label in labels]
            time_label = " 至\n".join(labels)
        self.range_text.setText(time_label)
        summary = PowerHistory.summarize(points, a, b)
        for key, value, unit, digits in (
            ("volts", summary.volts, "V", 2), ("amps", summary.amps, "A", 3),
            ("peak_watts", summary.peak_watts, "W", 2), ("average_watts", summary.average.watts, "W", 2),
        ):
            self.values[key].setText(f"— {unit}" if value is None else f"{value:.{digits}f} {unit}")
        average = summary.average
        coverage = f"{average.samples} 个样本 · 有效 {average.seconds:.1f} 秒"
        if rate is not None and not self.selection and not self.zoom_window:
            coverage += f"\n实际 {rate:.1f} Hz"
        self.coverage.setText(coverage)

    def save_data(self):
        if self._export is not None:
            return
        points = tuple(self.history.points)
        if not points:
            return
        wall_time_offset = time.time() - time.monotonic()
        default_name = time.strftime("电源曲线_%Y%m%d_%H%M%S.csv")
        dialog = QFileDialog(self, "保存曲线数据", "", "CSV 文件 (*.csv)")
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix("csv")
        dialog.selectFile(default_name)
        filename = dialog.selectedFiles()[0] if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        if filename is None:
            return
        self.save_button.setEnabled(False)
        self.save_button.setText("保存中…")
        # The non-daemon thread owns only an immutable snapshot. It can finish
        # the atomic replacement even if the chart dialog closes meanwhile.
        self._export = _CsvExport()
        self._export.done.connect(self._export_finished, Qt.ConnectionType.QueuedConnection)
        Thread(target=self._export.write, args=(filename, points, wall_time_offset),
               name="PowerModule CSV export", daemon=False).start()

    @Slot(str, int, float, str)
    def _export_finished(self, filename, count, coverage, error):
        self._export = None
        self.save_button.setText("保存数据")
        self.save_button.setEnabled(bool(self.history.points))
        if error:
            QMessageBox.critical(self, "保存失败", f"无法保存曲线数据。{error}")
        else:
            QMessageBox.information(self, "数据已保存",
                                    f"已保存 {count} 个样本，有效覆盖 {coverage:.1f} 秒。\n{filename}")

    def open_window(self):
        if self.dialog is not None:
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        self.dialog = QDialog(self)
        self.dialog.setWindowTitle("输出曲线")
        self.dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.dialog.resize(780, 560)
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(20, 18, 20, 18)
        pane = HistoryPane(self.history, standalone=True)
        pane.history_cleared.connect(self.resume)
        self.history_cleared.connect(pane.resume)
        pane.minutes.setValue(self.minutes.value())
        pane.view.setCurrentIndex(self.view.currentIndex())
        if self.snapshot is not None:
            pane.snapshot = self.snapshot
            pane.zoom_window = self.zoom_window
            pane.minutes.setEnabled(False)
            pane.resume_button.setEnabled(True)
            if self.selection is not None:
                pane.select_range(*self.selection)
            else:
                pane.refresh()
        layout.addWidget(pane)
        self.dialog.finished.connect(self.window_closed)
        self.dialog.show()

    def window_closed(self):
        self.dialog = None
