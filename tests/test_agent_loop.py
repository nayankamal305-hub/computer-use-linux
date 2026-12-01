import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "adapters" / "cli"))
sys.path.insert(0, str(ROOT / "core"))

import agent_loop


class TestAgentLoop(unittest.TestCase):
    def test_tool_and_done_regex_matching(self):
        sample = '''
Thinking aloud here
TOOL: computer-use-linux observe
computer-use-linux click @s1:e4 --after
DONE: clicked submit
'''
        tools = agent_loop._TOOL_RE.findall(sample)
        self.assertEqual(tools, ["computer-use-linux observe", "computer-use-linux click @s1:e4 --after"])
        done = agent_loop._DONE_RE.findall(sample)
        self.assertEqual(done, ["clicked submit"])

    def test_trim_keeps_head_tail_and_truncates_old_middle(self):
        short = ["h0", "h1", "h2", "m1", "t1", "t2"]
        self.assertEqual(agent_loop._trim(short, keep=3, head=3), short)

        hist = ["H0", "H1", "H2"] + [f"M{i}-" + ("x" * 100) for i in range(6)] + ["K0", "K1"]
        trimmed = agent_loop._trim(hist, keep=2, head=3, old_limit=20)
        self.assertEqual(trimmed[:3], ["H0", "H1", "H2"])
        self.assertEqual(trimmed[-2:], ["K0", "K1"])
        self.assertTrue(trimmed[3].startswith("(önceki 2 girdi atlandı)"))
        self.assertTrue(trimmed[4].endswith("(kısaltıldı)"))



class TestAgentLoopVersionFlag(unittest.TestCase):
    def test_version_flag_outputs_package_version(self):
        from computer_use_linux import __version__
        for flag in ("-V", "--version"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    agent_loop.main([flag])
            self.assertEqual(cm.exception.code, 0)
            self.assertTrue(buf.getvalue().strip().endswith(f" {__version__}"))

if __name__ == "__main__":
    unittest.main()
