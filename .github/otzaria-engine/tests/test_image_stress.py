import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


INFRA = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("run_image_stress", INFRA / "probes/run_image_stress.py")
stress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stress)


class ImageStressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "evidence"
        self.identity = dict(architecture="x64", engine_revision="a" * 40, build_sha="b" * 40)
        self.report = dict(
            schemaVersion=1, scenario="concurrent-raw-image-decode-and-render",
            minimumDurationMillis=25000, durationMillis=25200, workers=4,
            imageWidth=512, imageHeight=512, renderedFrames=120,
            decodedImagesPerWorker=[40, 50, 45, 46], errors=[], passed=True,
            architecture="x64", engineRevision="a" * 40, engineSourceCommit="b" * 40,
        )

    def launcher(self, name, body):
        path = self.root / f"{name}.py"
        path.write_text("import json, pathlib, sys, time\n" + body, encoding="utf-8")
        return [sys.executable, str(path)]

    def good_launcher(self):
        return self.launcher("good", f"pathlib.Path(sys.argv[-1]).write_text({json.dumps(json.dumps(self.report))})\n")

    def test_report_requires_real_frames_every_pipeline_and_pinned_identity(self):
        stress.validate_report(self.report, **self.identity)
        for change in (
            dict(renderedFrames=59), dict(durationMillis=24999),
            dict(decodedImagesPerWorker=[3000, 3000, 3000, 29]),
            dict(errors=["decode failed"]), dict(engineSourceCommit="c" * 40),
            dict(passed=False),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                stress.validate_report(self.report | change, **self.identity)

    def test_stock_crashes_do_not_hide_any_custom_trial(self):
        commands = {
            "stock": self.launcher("crash", "sys.stderr.write('simulated native crash\\n')\nsys.exit(37)\n"),
            "complete": self.good_launcher(),
        }
        result = stress.run_trials(commands, self.output, identity=self.identity)
        self.assertTrue(result["customAllPassed"])
        self.assertFalse(result["stockAllPassed"])
        self.assertFalse(result["releaseApproval"])
        self.assertEqual([trial["variant"] for trial in result["trials"]], ["stock", "complete", "complete", "stock", "stock", "complete"])
        stock = [trial for trial in result["trials"] if trial["variant"] == "stock"]
        self.assertTrue(all(trial["exitCode"] == 37 for trial in stock))
        self.assertIn("simulated native crash", (self.output / stock[0]["stderrFile"]).read_text())
        self.assertEqual(json.loads((self.output / "image-stress-results.json").read_text()), result)

    def test_stock_timeout_does_not_hide_custom_trials(self):
        commands = {
            "stock": self.launcher("hang", "time.sleep(3)\n"),
            "complete": self.good_launcher(),
        }
        result = stress.run_trials(commands, self.output, identity=self.identity, timeout=0.5)
        self.assertTrue(result["customAllPassed"])
        self.assertEqual(sum(trial["timedOut"] for trial in result["trials"]), 3)

    def test_custom_failure_is_not_waived_by_passing_stock(self):
        commands = {
            "stock": self.good_launcher(),
            "complete": self.launcher("custom-failure", "sys.exit(9)\n"),
        }
        result = stress.run_trials(commands, self.output, identity=self.identity)
        self.assertTrue(result["stockAllPassed"])
        self.assertFalse(result["customAllPassed"])
        self.assertEqual(len(result["trials"]), 6)


if __name__ == "__main__":
    unittest.main()
