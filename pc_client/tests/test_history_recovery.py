"""Tests for telemetry after link recovery, time accounting, display and export."""
import csv
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog

from pc_client.app import Window
from pc_client.chart import HistoryPane, OutputChart
from pc_client.connection import Client, DeviceError
from pc_client.history import Point, PowerHistory, save_csv
from pc_client.protocol import encode
from pc_client.tests.test_pc_switch_ui import SimulatedWorker


def state(ms, power_mw=30000):
    return dict(state_rev=1, uptime_ms=ms, mode="running",
                measured=dict(fresh=True, sampled_ms=ms, current_mA=10000,
                              voltage_mV=3000, power_mW=power_mw),
                applied=dict(group=0, voltage_mV=3000, current_mA=1000,
                             enabled=True, relay1=False, relay2=False))


class SamplingTests(IsolatedAsyncioTestCase):
    async def test_only_confirmed_period_from_same_link_is_used(self):
        client = Client(Mock())
        client.ready, client.link = True, object()
        client.info = dict(device_id="A", stream_period_ms=500)
        confirmed = dict(client.info, stream_period_ms=200)
        client.call = AsyncMock(side_effect=[{"ok": True}, {"data": confirmed}])
        result = await client.set_sampling_period(50)
        self.assertEqual([c.args for c in client.call.await_args_list],
                         [("set_stream_period", {"period_ms": 50}), ("get_info",)])
        self.assertEqual(result["stream_period_ms"], 200)
        self.assertEqual(client.info["stream_period_ms"], 200)
        client.call = AsyncMock(side_effect=[{}, {"data": dict(confirmed, device_id="B")}])
        with self.assertRaisesRegex(DeviceError, "READBACK_MISMATCH"):
            await client.set_sampling_period(50)
        client.call = AsyncMock(side_effect=[{}, {"data": dict(confirmed, min_stream_period_ms=500)}])
        with self.assertRaisesRegex(DeviceError, "READBACK_MISMATCH"):
            await client.set_sampling_period(50)

        async def replace_link(*args):
            client.link = object()
            return {}

        client.call = AsyncMock(side_effect=replace_link)
        with self.assertRaisesRegex(DeviceError, "LINK_ERROR"):
            await client.set_sampling_period(50)
        client.call.assert_awaited_once()


class TimeAccountingTests(TestCase):
    def test_arrival_jitter_does_not_change_sample_times_or_power(self):
        history = PowerHistory()
        for i in range(21):
            arrival = min(1, i * .05 + (.4 if i >= 10 else 0))
            history.record(state(i * 50, 0 if i < 10 else 20000), arrival, period_ms=50)
        result = history.average(history.points, 0, 2)
        self.assertAlmostEqual(result.seconds, 1)
        self.assertAlmostEqual(result.watts, 10.5)
        self.assertAlmostEqual(history.sample_rate(1), 20)

    def test_wrap_duplicate_gap_reboot_and_slow_sampling(self):
        h = PowerHistory()
        for ms, arrival in [(0xFFFFFFE2, 1), (20, 1.08), (20, 1.09), (5020, 6.05), (5070, 6.10)]:
            h.record(state(ms), arrival, period_ms=50)
        self.assertEqual([p.segment for p in h.points], [0, 0, 1, 1])
        self.assertAlmostEqual(h.average(h.points, 0, 10).seconds, .1)
        h.record(state(5), 7, period_ms=50)
        h.record(state(2505), 9.5, period_ms=2500)
        self.assertEqual([p.segment for p in h.points][-2:], [2, 2])
        self.assertAlmostEqual(h.average(h.points, 0, 10).seconds, 2.6)
        h.pause()
        h.record(state(2555), 10, period_ms=50)
        self.assertEqual(h.points[-1].segment, 3)

    def test_window_cache_clipping_gaps_and_expiration_match_raw_data(self):
        h = PowerHistory()
        h.retention = 30
        for i in range(3500):
            if i % 457 == 0:
                h.pause()
            h.record(state(i * 33, (i % 13) * 100), i * .033, period_ms=33)
            if i > 1000 and i % 173 == 0:
                start, end = i * .033 - 24.03, i * .033 - .2
                window = h.window(start, end)
                for a, b in ((start, end), (start + 2.13, end - .53),
                             (window[72].time, window[75].time)):
                    result = h.summarize(window, a, b)
                    expected = h.summarize(list(window), a, b)
                    self.assertAlmostEqual(result.average.watts, expected.average.watts)
                    self.assertAlmostEqual(result.average.seconds, expected.average.seconds)
                    self.assertEqual(result.average.samples, expected.average.samples)
                    self.assertEqual(result.peak_watts, expected.peak_watts)
        self.assertLessEqual(len(h._blocks), len(h.points) // 32 + 1)

    def test_failed_csv_keeps_preexisting_file(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "keep.csv"
            file.write_bytes(b"unchanged")
            with patch.object(Path, "replace", side_effect=PermissionError()):
                with self.assertRaises(PermissionError):
                    save_csv(file, (Point(1, 1, 0),), 0)
            self.assertEqual(file.read_bytes(), b"unchanged")
            self.assertEqual(list(Path(tmp).iterdir()), [file])


class HistoryUiTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with patch("pc_client.app.LinkWorker", SimulatedWorker), patch("pc_client.app.usb_ports", return_value=[]):
            self.w = Window()
        self.addCleanup(self.close_window)
        self.w.kind = "ble"
        self.info = dict(device_id="A", firmware="1.2.8", direct_control=True,
                         sx_model_raw=4008, sx_version_raw=100,
                         min_stream_period_ms=33, stream_period_ms=500)

    def close_window(self):
        self.w.jobs.clear()
        self.w.info = {}
        self.w.close()

    def test_automatic_recovery_waits_then_resynchronizes_and_reports_readback(self):
        w = self.w
        self.info["stream_period"] = True
        w.ble_recovery_changed(True, "recovering")
        w.disconnected("drop")
        w.connected(self.info, state(1))
        w.worker.client.set_sampling_period.assert_not_called()
        w.ble_recovery_changed(False, "restored")
        w.worker.client.set_sampling_period.assert_called_once_with(50)
        w.finished("采样频率", dict(self.info, stream_period_ms=200, min_stream_period_ms=200), "")
        self.assertEqual(w.sampling.currentText(), "5 Hz")
        self.assertEqual(w.period_ms, 200)
        self.assertIn("5 Hz", w.message.text())
        w.worker.client.change.assert_not_called()

    def test_low_mtu_already_at_slowest_rate_does_not_send(self):
        w = self.w
        w.connected(dict(self.info, stream_period=True, min_stream_period_ms=2500, stream_period_ms=2500),
                    state(1))
        w.worker.client.set_sampling_period.assert_not_called()
        self.assertEqual(w.sampling.currentText(), "0.4 Hz")
        self.assertIn("0.4 Hz", w.message.text())

    def test_ota_resynchronizes_only_after_confirm(self):
        w = self.w
        w.jobs.add("固件升级")
        w.connected(dict(self.info, stream_period=True), state(0))
        w.worker.client.set_sampling_period.assert_not_called()
        w.finished("固件升级", {"firmware": "1.2.8"}, "")
        w.worker.client.set_sampling_period.assert_called_once_with(50)
        w.finished("采样频率", None, "REPLY_TIMEOUT")
        self.assertEqual(w.sampling.currentText(), "2 Hz")

    def test_usb_restart_invalidates_old_scale_before_publishing_state(self):
        w = self.w
        w.kind = "usb"
        client = Client(w.worker)
        client.link = Mock()
        client.link.name = "usb"
        client.info = dict(self.info, sx_version_raw=200)
        client.latest = state(5000)
        w.connected(client.info, client.latest)
        client.ready = True
        client.receive(encode(dict(state(5), v=1, type="state")))
        self.assertIsNone(w.info["sx_model_raw"])
        self.assertIsNone(w.state["measured"]["power_mW"])
        self.assertEqual([p.watts for p in w.history.points], [30])
        w.worker.info_updated.emit(self.info)
        client.receive(encode(dict(state(55), v=1, type="state")))
        self.assertEqual([(p.watts, p.segment) for p in w.history.points], [(30, 0), (3, 1)])

    def test_late_model_does_not_record_tenfold_raw_units(self):
        w = self.w
        w.connected(dict(self.info, sx_model_raw=None, sx_version_raw=None), state(0))
        self.assertFalse(w.history.points)
        self.assertIsNone(w.state["measured"]["power_mW"])
        w.update_info(self.info)
        w.state_read(state(50), time.monotonic(), True)
        self.assertEqual([p.watts for p in w.history.points], [3.0])
        self.assertEqual(w.history.points[0].amps, 1.0)

    def test_switch_device_resets_both_frozen_views(self):
        w = self.w
        w.connected(self.info, state(0))
        pane = w.history_pane
        pane.refresh()
        pane.freeze()
        pane.select_range(pane.chart.start, pane.chart.end)
        pane.open_window()
        dialog = pane.dialog
        self.addCleanup(dialog.close)
        other = dialog.findChild(HistoryPane)
        self.assertIsNotNone(other.snapshot)
        w.disconnected("drop")
        w.connected(dict(self.info, device_id="B"), state(0, 5000))
        for view in (pane, other):
            view.refresh()
            self.assertIsNone(view.selection)
            self.assertIsNone(view.snapshot)
            self.assertEqual(view.values["peak_watts"].text(), "0.50 W")
            self.assertEqual([p.watts for p in view.chart.points], [.5])

    def test_narrow_spikes_survive_cached_reduction_in_each_lane(self):
        h = self.w.history
        for i in range(18000):
            h.points.append(Point(i / 30, 100 if i == 81 else 1, 0 if i < 8910 else 1,
                                  10 if i == 92 else 2, 5 if i == 113 else .1))
        chart = OutputChart()
        chart.set_data(h.window(0, 600), 0, 600, None, 0)
        plot = chart.prepare_plot(330)
        for axis, expected in enumerate((10, 5, 100)):
            spec, tick, segments = plot[axis]
            self.assertEqual(len(segments), 2)
            self.assertEqual(max(getattr(p, spec[0]) for s in segments for p in s), expected)

    def test_csv_in_background_uses_click_snapshot_and_reports_coverage(self):
        pane = self.w.history_pane
        pane.history.points.extend([Point(10, 4, 0), Point(11, 3, 0), Point(17, 5, 1)])
        pane.refresh()
        started, release = Event(), Event()
        threads = []

        def delayed(*args):
            threads.append(get_ident())
            started.set()
            release.wait(timeout=3)
            return save_csv(*args)

        with TemporaryDirectory() as tmp, patch("pc_client.chart.save_csv", delayed), \
                patch("pc_client.chart.QFileDialog") as dialog, \
                patch("pc_client.chart.QMessageBox.information") as done:
            path = Path(tmp) / "trial.csv"
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.selectedFiles.return_value = [str(path)]
            try:
                pane.save_data()
                self.assertTrue(started.wait(timeout=2))
                self.assertNotEqual(threads, [get_ident()])
                pane.history.clear()
                pane.refresh()
                self.assertFalse(pane.save_button.isEnabled())
            finally:
                release.set()
            deadline = time.monotonic() + 3
            while not done.called and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(.005)
            done.assert_called_once()
            self.assertIn("1.0 秒", done.call_args.args[2])
            with path.open(encoding="utf-8-sig") as f:
                self.assertEqual([row[3] for row in list(csv.reader(f))[1:]], ["4", "3", "5"])
