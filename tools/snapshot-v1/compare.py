"""Rotate three standalone builds through identical disposable V1 workloads."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

CASES = {"pages": 2, "small": 3, "objects": 1, "bytes": 2}
VARIANTS = ("stock", "corrected", "revised")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for variant in VARIANTS:
        parser.add_argument(variant, type=Path)
    parser.add_argument("output", type=Path, help="new directory for JSONL and stderr")
    parser.add_argument("--profiles", choices=CASES, nargs="+", default=list(CASES))
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    hashes = {}
    failed = 0
    for profile in args.profiles:
        reference = None
        for trial in range(3):
            for variant in VARIANTS[trial:] + VARIANTS[:trial]:
                name = f"{profile}-{trial + 1}-{variant}"
                cmd = [sys.executable, Path(__file__).with_name("run.py"), getattr(args, variant),
                       "--matched", "--profile", profile, "--cycles", str(CASES[profile])]
                output = args.output / f"{name}.jsonl"
                with output.open("xb") as out, output.with_suffix(".err").open("xb") as err:
                    status = subprocess.run(cmd, stdout=out, stderr=err).returncode
                rows = [json.loads(line) for line in output.read_text(encoding="utf8").splitlines()]
                if len(rows) != CASES[profile] + 2 or "restored" not in rows[-1]:
                    raise RuntimeError(f"{name}: incomplete run, inspect {output.with_suffix('.err')}")
                header, *captures, recovery = rows
                for key, value in ((variant, header["server_sha256"]), ("wasm", header["module_sha256"])):
                    if hashes.setdefault(key, value) != value:
                        raise RuntimeError(f"{name}: {key} changed")
                dataset = [(c["rows"], c["links"] + c["writes"]) for c in captures]
                if reference is None:
                    reference = dataset
                if reference != dataset:
                    raise RuntimeError(f"{name}: {dataset} does not match {reference}")
                errors = sum(recovery[k] for k in ("timeouts", "snapshot_errors", "segment_errors"))
                if bool(status) != bool(errors):
                    raise RuntimeError(f"{name}: unexpected exit code {status}")
                failed += bool(status)
                print(name, "FAIL" if status else "PASS", "peak read ms",
                      [c["reads"]["max_ms"] for c in captures], flush=True)
    if len(set(hashes[v] for v in VARIANTS)) != 3:
        raise RuntimeError("expected three different servers")
    print(f"{failed} runs failed the zero-error criterion")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
