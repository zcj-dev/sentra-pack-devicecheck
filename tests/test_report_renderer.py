"""Offline tests for ReportRenderer.render (stdlib only)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ReportRenderer import render  # noqa: E402

SAMPLE = {
    "hostname": "DEMO-PC",
    "timestamp": "2026-10-28T23:12:16+08:00",
    "verdict": {
        "ramTier": "mid",
        "bestModel": "qwen2.5:7b",
        "bestGenTokPerSec": 4.2,
        "viableUseCases": ["document-summary", "private-kb-assistant"],
    },
    "ollama": {},
}


class TestRender(unittest.TestCase):
    def test_renders_title_and_host(self):
        out = render(SAMPLE)
        self.assertIn("# AI 端侧部署体检报告", out)
        self.assertIn("DEMO-PC", out)

    def test_includes_verdict_conclusion(self):
        out = render(SAMPLE)
        self.assertIn("结论", out)
        self.assertIn("qwen2.5:7b", out)

    def test_handles_empty_dict(self):
        out = render({})
        self.assertIn("AI 端侧部署体检报告", out)

    def test_unknown_ram_tier_falls_back(self):
        d = dict(SAMPLE)
        d["verdict"] = dict(SAMPLE["verdict"], ramTier="unknown-tier")
        out = render(d)
        self.assertIn("unknown-tier", out)


if __name__ == "__main__":
    unittest.main()
