"""Collect alternating stock/custom image stress trials without hiding a crash.

Both launchers must contain the identical official AOT snapshot. A stock failure
is observational evidence. Every custom trial must pass for this command to pass;
this synthetic runtime check never grants release approval or waives native tests.
"""

import argparse
import json
from pathlib import Path
import subprocess
import time


def validate_report(report, *, architecture, engine_revision, build_sha):
    if not isinstance(report, dict):
        raise ValueError("The image stress report must be a JSON object")
    expected = {
        "schemaVersion": 1,
        "scenario": "concurrent-raw-image-decode-and-render",
        "minimumDurationMillis": 25000,
        "workers": 4,
        "imageWidth": 512,
        "imageHeight": 512,
        "architecture": architecture,
        "engineRevision": engine_revision,
        "engineSourceCommit": build_sha,
    }
    if any(report.get(key) != value for key, value in expected.items()):
        raise ValueError("The image stress scenario or pinned build identity differs")
    counts = report.get("decodedImagesPerWorker")
    if (
        report.get("passed") is not True
        or type(report.get("durationMillis")) is not int
        or report["durationMillis"] < 25000
        or type(report.get("renderedFrames")) is not int
        or report["renderedFrames"] < 60
        or not isinstance(counts, list)
        or len(counts) != 4
        or any(type(count) is not int or count < 30 for count in counts)
        or report.get("errors") != []
    ):
        raise ValueError("Image stress did not complete every duration/frame/decode/error requirement")


def run_trial(command, output, variant, round_number, *, timeout, identity):
    prefix = f"image-stress-{variant}-{round_number}"
    report_path = output / f"{prefix}.json"
    stdout_path = output / f"{prefix}.stdout.log"
    stderr_path = output / f"{prefix}.stderr.log"
    if report_path.exists():
        raise ValueError("Image stress reports must not be reused from an earlier trial")
    result = {
        "variant": variant,
        "round": round_number,
        "reportFile": report_path.name,
        "stdoutFile": stdout_path.name,
        "stderrFile": stderr_path.name,
        "exitCode": None,
        "timedOut": False,
        "passed": False,
    }
    started = time.monotonic()
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        try:
            completed = subprocess.run(
                [*command, "--image-stress", str(report_path.resolve())],
                cwd=Path(command[0]).resolve().parent,
                stdout=stdout,
                stderr=stderr,
                check=False,
                timeout=timeout,
            )
            result["exitCode"] = completed.returncode
        except subprocess.TimeoutExpired:
            # subprocess.run kills and waits for the direct GUI app process.
            result["timedOut"] = True
        except OSError as error:
            result["launchError"] = str(error)
    result["elapsedSeconds"] = round(time.monotonic() - started, 3)
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            result["report"] = report
            validate_report(report, **identity)
            result["reportValidated"] = True
        except (ValueError, OSError) as error:
            result["reportValidated"] = False
            result["validationError"] = str(error)
    else:
        result["reportValidated"] = False
        result["validationError"] = "The process did not produce its JSON report"
    result["passed"] = (
        result["exitCode"] == 0
        and not result["timedOut"]
        and result["reportValidated"]
    )
    return result


def run_trials(commands, output, *, identity, timeout=120):
    output.mkdir(parents=True, exist_ok=True)
    summary = {
        "schemaVersion": 1,
        "scenario": "concurrent-raw-image-decode-and-render",
        "architecture": identity["architecture"],
        "sourceCommit": identity["build_sha"],
        "runsPerEngine": 3,
        "timeoutSecondsPerTrial": timeout,
        "diagnosticOnly": True,
        "releaseApproval": False,
        "scope": "Synthetic image upload stress on this runner; stock failures are observations, not an automatic D3D diagnosis or a guarantee for other drivers.",
        "customAllPassed": False,
        "stockAllPassed": False,
        "trials": [],
    }
    for round_number in range(1, 4):
        variants = ("stock", "complete") if round_number % 2 else ("complete", "stock")
        for variant in variants:
            summary["trials"].append(run_trial(
                commands[variant], output, variant, round_number,
                timeout=timeout, identity=identity,
            ))
            for variant_name, key in (("stock", "stockAllPassed"), ("complete", "customAllPassed")):
                trials = [trial for trial in summary["trials"] if trial["variant"] == variant_name]
                summary[key] = len(trials) == 3 and all(trial["passed"] for trial in trials)
            # Keep observations even if a later process or job is interrupted.
            (output / "image-stress-results.json").write_text(
                json.dumps(summary, indent=2) + "\n", encoding="utf-8",
            )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--arch", required=True, choices=("x64", "arm64"))
    parser.add_argument("--engine-revision", required=True)
    parser.add_argument("--build-sha", required=True)
    args = parser.parse_args()
    commands = {
        variant: [str((args.root / f"probe-{variant}" / "paragraph_probe.exe").resolve())]
        for variant in ("stock", "complete")
    }
    summary = run_trials(commands, args.output, identity={
        "architecture": args.arch,
        "engine_revision": args.engine_revision,
        "build_sha": args.build_sha,
    })
    print(json.dumps({key: summary[key] for key in ("customAllPassed", "stockAllPassed", "releaseApproval")}))
    parser.exit(0 if summary["customAllPassed"] else 1)


if __name__ == "__main__":
    main()
