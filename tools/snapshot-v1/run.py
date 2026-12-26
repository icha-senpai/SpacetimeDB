"""Black-box V1 snapshot and replay probe. Only talks to its own disposable servers."""
import argparse
import hashlib
import http.client
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
WASM = HERE / "target/wasm32-unknown-unknown/release/snapshot_v1_probe.wasm"
DB = "/v1/database/v1probe"
# Segment threshold and payload width. Distinct large strings become separate blobs.
PROFILES = {
    "small": (8 * 2**20, 4096),
    "pages": (32 * 2**20, 940),
    "bytes": (1100 * 2**20, 262144),
    "control": (80 * 2**20, 2048),
    "objects": (80 * 2**20, 1152),
}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


class Server:
    def __init__(self, root):
        self.root = root
        self.headers = {}
        self.start = threading.Event()
        self.objects = threading.Event()
        self.saved = threading.Event()
        self.compressed = threading.Event()
        self.snapshot_errors = 0
        self.segment_errors = 0

    def arm(self):
        for event in (self.start, self.objects, self.saved, self.compressed):
            event.clear()
        self.capture = {}

    def consume(self, stream):
        for line in stream:
            line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            if match := re.search(r"Starting SpacetimeDB listening on 127\.0\.0\.1:(\d+)", line):
                self.port = int(match[1])
                self.listening.set()
            if match := re.search(r"restored from snapshot of tx_offset (\d+)", line):
                self.restored = int(match[1])
            if match := re.search(r"Capturing snapshot .* at TX offset (\d+)", line):
                self.capture["offset"] = int(match[1])
                self.start.set()
            if match := re.search(r"Released snapshot write lock .* after (\S+)", line):
                self.capture["lock"] = match[1]
            if match := re.search(r"Hardlinked (\d+) objects and wrote (\d+)", line):
                self.capture["links"], self.capture["writes"] = map(int, match.groups())
                if staged := re.search(r"(\d+) bytes staged, (\d+) objects handled inline", line):
                    self.capture["bytes"], self.capture["inline"] = map(int, staged.groups())
                self.objects.set()
            if match := re.search(r"Captured snapshot .* at TX offset (\d+) in (\S+)", line):
                self.capture["saved_offset"] = int(match[1])
                self.capture["duration"] = match[2]
                self.saved.set()
            if "Compressed snapshot range" in line:
                self.compressed.set()
            if "Error compressing snapshot range" in line:
                # The worker still publishes the completed capture. Test its
                # recovery, but fail the run after reporting the other results.
                self.snapshot_errors += 1
                self.compressed.set()
            if "failed to compress segments" in line:
                self.segment_errors += 1
                print("Warning: segment compression failed (separate from snapshot compression)", file=sys.stderr)
            if "Error compressing snapshot" in line or "SnapshotWorker:" in line or "panicked at" in line:
                print(re.sub("[0-9a-f]{64}", "[db]", line.strip()), file=sys.stderr)

    def request(self, method, path, body=None, kind="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=240)
        try:
            conn.request(method, path, body, {"Content-Type": kind, **self.headers})
            response = conn.getresponse()
            data = response.read()
            if response.status >= 400:
                raise RuntimeError(response.status, path)
            return data
        finally:
            conn.close()

    def sql(self, query):
        return json.loads(self.request("POST", DB + "/sql", query, "text/plain"))[0]["rows"]

    def call(self, name, *args):
        self.request("POST", DB + "/call/" + name, json.dumps(args))

    @contextmanager
    def running(self, exe):
        self.arm()
        self.listening = threading.Event()
        self.restored = None
        env = os.environ.copy()
        # Let the child reserve its own port. Never publish to a caller-supplied URL.
        proc = subprocess.Popen(
            [exe, "start", "--listen-addr", "127.0.0.1:0", "--non-interactive",
             "--data-dir", self.root / "data", "--jwt-priv-key-path", self.root / "key",
             "--jwt-pub-key-path", self.root / "key.pub"],
            cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf8", errors="replace",
        )
        reader = threading.Thread(target=self.consume, args=(proc.stdout,), daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + 60
            while not self.listening.wait(0.1):
                check(proc.poll() is None and time.monotonic() < deadline, "test server startup failed")
            self.request("GET", "/v1/ping")
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=90)
            reader.join(timeout=5)
            check(not reader.is_alive(), "log reader did not stop")
            proc.stdout.close()


def summary(samples):
    ordered = sorted(samples)
    check(ordered, "no latency samples")
    return {"n": len(samples), "median_ms": round(statistics.median(samples), 2),
            "p99_ms": round(ordered[(99 * len(samples) - 1) // 100], 2),
            "max_ms": round(ordered[-1], 2)}


class Workload:
    def __init__(self, server, profile):
        self.server = server
        self.segment, self.width = PROFILES[profile]
        self.rows = 0
        self.confirmed = set()
        self.uncertain = set()
        self.next_id = 1

    def populate(self):
        # Stop as soon as the server reports rotation, including if the final
        # reducer is still waiting for a durability acknowledgement.
        batch = min(1000, 2**21 // self.width)
        for _ in range(self.segment // (batch * self.width) + 3):
            if self.server.start.is_set():
                break
            self.server.call("fill", self.rows + 1, batch, self.width)
            self.rows += batch
        check(self.server.start.wait(15), "no snapshot after filling a segment")

    def probe(self, write, write_limit):
        samples = []
        during = 0
        for _ in range(12000):
            t = time.monotonic()
            if write:
                ident = self.next_id
                self.next_id += 1
                try:
                    self.server.call("record", ident)
                except RuntimeError as error:
                    if error.args[0] != 504:
                        raise
                    # A durability timeout isn't a rejection. Never retry the ID.
                    self.uncertain.add(ident)
                else:
                    self.confirmed.add(ident)
                    during += int(not self.server.objects.is_set())
            else:
                check(self.server.sql("SELECT id FROM payload WHERE id = 0") == [[0]], "missing sentinel")
                during += int(not self.server.objects.is_set())
            samples.append((time.monotonic() - t) * 1000)
            if write and len(samples) == write_limit:
                break
            if self.server.saved.wait(0.05):
                break
        return {**summary(samples), "before_objects_finished": during}

    def cycle(self, interrupt, proc, write_limit):
        server = self.server
        server.arm()
        with ThreadPoolExecutor(3) as pool:
            fill = pool.submit(self.populate)
            fill.add_done_callback(lambda job: server.start.set() if job.exception() else None)
            check(server.start.wait(240), "timed out waiting for rotation")
            if fill.done():
                fill.result()
            if interrupt:
                fill.result()
                server.call("record", self.next_id)
                self.confirmed.add(self.next_id)
                check(not server.objects.is_set(), "missed interruption window")
                proc.kill()
                return {"interrupted": server.capture["offset"]}
            read = pool.submit(self.probe, False, None)
            write = pool.submit(self.probe, True, write_limit)
            fill.result()
            reads, writes = read.result(), write.result()
        check(server.saved.is_set() and server.compressed.wait(600), "snapshot or compression incomplete")
        offset = server.capture["offset"]
        check(server.capture["saved_offset"] == offset, "unexpected completion offset")
        # Only the newest manifest is guaranteed not to have been compressed.
        manifest = next((server.root / "data/replicas").glob(
            f"*/snapshots/{offset:020d}.snapshot_dir/{offset:020d}.snapshot_bsatn"), None)
        check(manifest is not None, "manifest missing")
        with manifest.open("rb") as source:
            # 32-byte digest, BSATN byte-array length, magic, then format version.
            check(source.read(41)[36:] == b"txyz\x01", "not a V1 snapshot")
        return {**server.capture, "reads": reads, "writes_http": writes, "rows": self.rows}

    def verify(self):
        sql = self.server.sql
        ids = {row[0] for row in sql("SELECT id FROM receipt")}
        check(ids, "no probe receipts")
        check(self.confirmed <= ids <= self.confirmed | self.uncertain, "lost or unexpected writes")
        check(sql("SELECT value FROM payload WHERE id = 0") == [[f"{max(ids):04096}"]], "wrong sentinel")
        check(sql("SELECT COUNT(*) AS n FROM payload") == [[self.rows + 1]], "wrong payload count")
        # Bound response size even when each string is 256 KiB.
        batch = 2**22 // self.width
        for lo in range(1, self.rows + 1, batch):
            hi = min(self.rows + 1, lo + batch)
            actual = sql(f"SELECT * FROM payload WHERE id >= {lo} AND id < {hi}")
            check(len(actual) == hi - lo, f"missing payload at {lo}")
            for expected, (key, value) in enumerate(sorted(actual), lo):
                check(key == expected and value == f"{key:0{self.width}}", f"bad payload at {expected}")
        return ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", type=Path)
    parser.add_argument("--profile", choices=PROFILES, default="small")
    parser.add_argument("--cycles", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--matched", action="store_true",
                        help="issue exactly one probe mutation between successive captures")
    parser.add_argument("--interrupt", action="store_true", help="kill the disposable server during the last capture")
    args = parser.parse_args()
    exe = args.server.resolve(strict=True)
    with exe.open("rb") as binary:
        server_hash = hashlib.file_digest(binary, "sha256").hexdigest()
    wasm = WASM.read_bytes()
    print(json.dumps({"server_sha256": server_hash, "module_sha256": hashlib.sha256(wasm).hexdigest(),
                      "profile": args.profile, "cycles": args.cycles, "interrupt": args.interrupt,
                      "matched": args.matched}), flush=True)
    with tempfile.TemporaryDirectory(prefix="v1-probe-") as tmp:
        root = Path(tmp)
        server = Server(root)
        workload = Workload(server, args.profile)
        (root / "data").mkdir()
        (root / "data/config.toml").write_text(
            f"[commitlog]\nmax-segment-size = {workload.segment}\n"
            '[logs]\ndirectives=["spacetimedb_standalone=info","spacetimedb_engine=info",'
            '"spacetimedb_datastore=info","spacetimedb_snapshot=info"]\n')
        with server.running(exe) as proc:
            token = json.loads(server.request("POST", "/v1/identity", b""))["token"]
            server.headers["Authorization"] = "Bearer " + token
            server.request("PUT", DB, wasm, "application/octet-stream")
            check(server.compressed.wait(60), "initial snapshot not complete")
            last_good = server.capture["saved_offset"]
            for i in range(args.cycles):
                final = i == args.cycles - 1
                result = workload.cycle(args.interrupt and final, proc, 1 if args.matched and not final else None)
                print(json.dumps(result), flush=True)
                last_good = result.get("saved_offset", last_good)
            before = None if args.interrupt else workload.verify()
        with server.running(exe):
            after = workload.verify()
            check(server.restored == last_good, f"expected restore {last_good}, got {server.restored}")
            check(before is None or before == after, "receipt set changed across restart")
            print(json.dumps({"restored": last_good, "payloads_verified": workload.rows,
                              "snapshot_errors": server.snapshot_errors, "segment_errors": server.segment_errors,
                              "confirmed": len(workload.confirmed), "timeouts": len(workload.uncertain),
                              "timeouts_recovered": len(after & workload.uncertain)}), flush=True)
            check(not workload.uncertain, "durability confirmation timeout(s), see counts above")
            check(not server.snapshot_errors and not server.segment_errors, "compression failed, see counts above")


if __name__ == "__main__":
    main()
