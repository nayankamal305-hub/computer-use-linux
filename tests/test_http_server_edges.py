import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "adapters" / "http"))
sys.path.insert(0, str(ROOT / "core"))

import server


class TestHttpServerEdges(unittest.TestCase):
    def test_host_name_and_need(self):
        self.assertEqual(server._host_name("127.0.0.1:8788"), "127.0.0.1")
        self.assertEqual(server._host_name("[::1]:8788"), "[::1]")
        self.assertEqual(server._host_name("localhost"), "localhost")
        self.assertEqual(server._need({"x": 7}, "x"), 7)
        with self.assertRaises(server.BadRequest):
            server._need({}, "x")

    def test_batch_validation_and_stop_on_error(self):
        for bad in ({}, {"steps": []}, {"steps": "nope"}, {"steps": [{"method": "batch"}]}, {"steps": [{"method": "launch"}]}):
            with self.assertRaises(server.BadRequest):
                server._batch(bad)

        def fake_dispatch(m, body):
            if m == "boom":
                raise RuntimeError("step failed")
            return {"did": m}

        with mock.patch.object(server, "_dispatch", side_effect=fake_dispatch):
            ok_res = server._batch({"steps": [{"method": "caps"}, {"method": "windows"}]})
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["skipped"], 0)

            err_res = server._batch({"steps": [{"method": "caps"}, {"method": "boom"}, {"method": "windows"}]})
            self.assertFalse(err_res["ok"])
            self.assertEqual(err_res["skipped"], 1)
            self.assertEqual(len(err_res["steps"]), 2)


    def test_move_endpoint_translates_coords_and_requires_xy(self):
        moved = []
        fake_nr = mock.Mock()
        fake_nr.screen_point.side_effect = lambda x, y, fs: (int(x * 2), int(y * 2)) if fs else (int(x), int(y))
        fake_nr.move.side_effect = lambda x, y: (moved.append((x, y)) or True)

        with mock.patch.object(server, "get_nr", return_value=fake_nr):
            res = server._dispatch("move", {"x": 10, "y": 20, "from_screenshot": True})
            self.assertEqual(res, {"ok": True, "at": [20, 40]})
            self.assertEqual(moved[-1], (20, 40))

            res2 = server._dispatch("move", {"x": 15, "y": 25, "from_screenshot": False})
            self.assertEqual(res2, {"ok": True, "at": [15, 25]})
            self.assertEqual(moved[-1], (15, 25))

            with self.assertRaises(server.BadRequest):
                server._dispatch("move", {"x": 10})

    def test_health_endpoint_includes_package_version(self):
        from computer_use_linux import __version__
        handler = object.__new__(server.Handler)
        handler.path = "/health"
        sent = {}
        handler._send = lambda code, obj: sent.update(code=code, obj=obj)
        handler.do_GET()
        self.assertEqual(sent["code"], 200)
        self.assertEqual(sent["obj"], {"ok": True, "version": __version__})

    def test_drag_forwards_button_and_steps_and_validates(self):
        calls = []
        fake_nr = mock.Mock()
        fake_nr.screen_point.side_effect = lambda x, y, _fs: (int(x), int(y))
        def fake_drag(x1, y1, x2, y2, button="left", steps=12):
            if button not in ("left", "right", "middle"):
                raise ValueError(f"bilinmeyen fare düğmesi: {button}")
            calls.append((x1, y1, x2, y2, button, steps))
            return True
        fake_nr.drag.side_effect = fake_drag

        with mock.patch.object(server, "get_nr", return_value=fake_nr):
            res1 = server._dispatch("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})
            self.assertEqual(res1, {"ok": True})
            self.assertEqual(calls[-1], (1, 2, 3, 4, "left", 12))

            res2 = server._dispatch("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "button": "right", "steps": 6})
            self.assertEqual(res2, {"ok": True})
            self.assertEqual(calls[-1], (1, 2, 3, 4, "right", 6))

            with self.assertRaises(ValueError):
                server._dispatch("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "button": "side"})
            with self.assertRaises(ValueError):
                server._dispatch("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "steps": "fast"})
            with self.assertRaises(ValueError):
                server._dispatch("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "steps": True})




    def test_numeric_inputs_reject_bool_and_non_finite_with_bad_request(self):
        fake_nr = mock.Mock()
        fake_nr.screen_point.side_effect = lambda x, y, fs: (int(x), int(y))
        with mock.patch.object(server, "get_nr", return_value=fake_nr):
            for bad in (True, False, float("nan"), float("inf"), float("-inf")):
                with self.assertRaises(server.BadRequest):
                    server._dispatch("click_at", {"x": bad, "y": 10})
                with self.assertRaises(server.BadRequest):
                    server._dispatch("drag", {"x1": 0, "y1": 0, "x2": bad, "y2": 10})
                with self.assertRaises(server.BadRequest):
                    server._dispatch("move", {"x": bad, "y": 10})
            for bad_int in (True, False, 1.5):
                with self.assertRaises(server.BadRequest):
                    server._dispatch("scroll", {"steps": bad_int})

    def test_screenshot_png_acquires_lock(self):
        fake_nr = mock.Mock()
        fake_nr.last_screenshot.return_value = None
        entered = []
        class SpyLock:
            def __enter__(self): entered.append(True)
            def __exit__(self, *args): return False
        handler = object.__new__(server.Handler)
        handler.path = "/screenshot.png"
        handler._browser_blocked = lambda: False
        handler._authed = lambda: True
        sent = {}
        handler._send = lambda code, obj: sent.update(code=code, obj=obj)
        with mock.patch.object(server, "_LOCK", SpyLock()), mock.patch.object(server, "get_nr", return_value=fake_nr):
            handler.do_GET()
        self.assertEqual(entered, [True])
        self.assertEqual(sent["code"], 404)



class TestHttpVersionFlag(unittest.TestCase):
    def test_version_flag_outputs_package_version(self):
        from computer_use_linux import __version__
        for flag in ("-V", "--version"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    server.main([flag])
            self.assertEqual(cm.exception.code, 0)
            self.assertTrue(buf.getvalue().strip().endswith(f" {__version__}"))

if __name__ == "__main__":
    unittest.main()
