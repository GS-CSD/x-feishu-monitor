import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from x_monitor.scan_settings import load_scan_settings, save_scan_settings, wait_next_scan


class ScanSettingsTests(unittest.TestCase):
    def test_default_save_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'scan.json'
            self.assertEqual(load_scan_settings(path)['interval_seconds'], 120)
            save_scan_settings({'interval_seconds': 300}, path)
            self.assertEqual(load_scan_settings(path)['interval_seconds'], 300)
            self.assertEqual(json.loads(path.read_text()), {'interval_seconds': 300})

    def test_invalid_never_overwrites(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'scan.json'
            save_scan_settings({'interval_seconds': 120}, path)
            original = path.read_bytes()
            for value in [0, 59, 86401, 60.5, True, '120', None, float('nan')]:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    save_scan_settings({'interval_seconds': value}, path)
                self.assertEqual(path.read_bytes(), original)

    def test_corrupt_file_is_not_silently_defaulted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'scan.json'
            path.write_text('{broken')
            with self.assertRaises(ValueError):
                load_scan_settings(path)


class ScanWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_shortened_interval_wakes_waiting_scan(self):
        interval = [300]
        closed = asyncio.Event()
        task = asyncio.create_task(wait_next_scan(closed, 0, lambda: interval[0], clock=lambda: 150, poll_seconds=0.005))
        await asyncio.sleep(0.015)
        self.assertFalse(task.done())
        interval[0] = 120
        self.assertFalse(await asyncio.wait_for(task, timeout=0.1))

    async def test_extended_interval_does_not_keep_old_deadline(self):
        interval = [120]
        now = [100]
        task = asyncio.create_task(wait_next_scan(asyncio.Event(), 0, lambda: interval[0], clock=lambda: now[0], poll_seconds=0.005))
        await asyncio.sleep(0.01)
        interval[0] = 300
        now[0] = 150
        await asyncio.sleep(0.015)
        self.assertFalse(task.done())
        now[0] = 301
        self.assertFalse(await asyncio.wait_for(task, timeout=0.1))

    async def test_browser_close_interrupts_long_wait(self):
        closed = asyncio.Event()
        task = asyncio.create_task(wait_next_scan(closed, 0, lambda: 86400, clock=lambda: 1))
        closed.set()
        self.assertTrue(await asyncio.wait_for(task, timeout=0.1))


if __name__ == '__main__':
    unittest.main()
