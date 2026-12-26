# SpacetimeDB 2.19.0 V1 snapshot probe

See the [Windows three-way comparison](THREE-WAY.md) and [36 run records](windows.jsonl).

This is a synthetic **standalone** test. No game data, Unity, account, or hosted
server is needed. Supply a trusted local executable, never a production URL.
The runner starts a child on an OS-assigned loopback port with temporary keys
and data, publishes the fixture there, kills that child, restarts against the
same temporary files and checks recovery. It deletes the disposable directory
on exit. Do not put the fixture in a real database.

From this directory, with Python 3.11+, Cargo and the `wasm32-unknown-unknown`
target installed for Rust 1.100.1 (the fixture toolchain). If using the MSVC
linker rather than `lld-link`, first set
`$env:CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER='link.exe'` in PowerShell.

```sh
cargo +1.100.1 build --locked --target-dir target --target wasm32-unknown-unknown --release
python run.py /path/to/spacetimedb-standalone --cycles 3
python run.py /path/to/spacetimedb-standalone --profile bytes --cycles 2
python run.py /path/to/spacetimedb-standalone --profile control
python run.py /path/to/spacetimedb-standalone --profile objects
python run.py /path/to/spacetimedb-standalone --cycles 2 --interrupt
```

Start small. The larger cases intentionally drive disk and memory pressure:
run one child at a time, on a separate test machine from real users. Allow
multiple times the target payload size for RAM and disk, including commitlogs,
indexes, staged bytes, temporary files and uncompressed historical snapshots.
Each additional cycle **grows** the database by roughly one segment.

| Profile | Rotation threshold | Bytes per unique value | What to look for |
|---|---:|---:|---|
| `small` | 8 MiB | 4,096 | Repeated snapshots, mutations and object reuse |
| `pages` | 32 MiB | 940 | Reuse unchanged pages instead of separate blobs |
| `bytes` | 1,100 MiB | 262,144 | Cross 1 GiB of payload without reaching 65,536 objects |
| `control` | 80 MiB | 2,048 | Similar total bytes to `objects`, fewer files |
| `objects` | 80 MiB | 1,152 | Cross 65,536 objects while well below 1 GiB |

The thresholds control the test server's commitlog rotation, **not** the exact
snapshot size. Only the temporary server config changes. The probe consumes 2.19.0
log markers, not a stable cross-version API.

## Three-way runs

Use [stock](https://github.com/clockworklabs/SpacetimeDB/tree/204c032b3fd616d2705b71e1974a02a123fbd969),
[corrected](https://github.com/icha-senpai/SpacetimeDB/tree/b99728c4352423b4e8f19dc3641f2acb14e2c23a) and
[revised](https://github.com/icha-senpai/SpacetimeDB/tree/4b0f1cbf2e9812b5f7dca9902fcf65aabd43a597). Build the
servers at the repository root, saving each executable outside the build tree.
On Windows set `CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER=link.exe`,
`CARGO_PROFILE_RELEASE_LTO=off` and `CARGO_PROFILE_RELEASE_DEBUG=0` for all three.
With the module built, from this directory run:

```sh
python compare.py stock.exe corrected.exe revised.exe /path/to/new-results
```

The optional `--profiles pages small objects bytes` selects cases. Each profile
runs each binary three times in cyclic order, one server at a time. The runner
requires a fresh output directory and saves stdout and stderr separately.
It checks binary and module hashes, payload counts and snapshot object counts.
`--matched` limits the write probe to one mutation on each nonfinal capture
so later datasets don't grow in proportion to the preceding capture duration.
The last capture has continuous probes. Offsets and identities can differ.
The comparator continues after observed compression errors and HTTP 504s when
recovery checks complete, then returns nonzero. Incomplete runs abort.

## Reading results

Standard output is JSON Lines. Save it along with stderr, platform, binary
hashes and the build recipe. Each measured cycle starts when the runner sees
`Capturing snapshot` after the initial publication. Independent clients issue
one point read and one mutation at a time, each waiting 50 ms after a response.
The mutation updates an existing blob and inserts a receipt with a unique ID.
This is closed-loop sampling: it does not model a fixed arrival rate or all
multiplayer clients. A long stall suppresses further samples. For small sample
counts p99 may equal the maximum.

- `lock` is the instrumented lock hold time, absent on the baseline.
  `duration` includes persistence, not later compression. Neither is HTTP latency.
- `bytes` is staged payload, not peak RSS. `inline` counts objects written or
  hardlinked synchronously. `links` and `writes` cover the whole snapshot.
- `before_objects_finished` counts responses observed before the object writer's
  completion log, not before final sync. The two workers start independently,
  so do not interpret this as throughput without considering elapsed duration.
- A 504 is treated as an uncertain outcome, never retried. The final record
  reconciles receipts and reports recovered timeouts. Any timeout still fails
  the run. Other HTTP errors, missing rows, incorrect payloads, missing manifests
  and unexpected restore offsets also fail the run.
- The normal run checks every generated payload, the latest sentinel and the
  receipt set before and after restart. Recovery includes transaction-log replay.
  `--interrupt` instead kills the test process during the final snapshot after
  one confirmed mutation and checks recovery from the preceding good snapshot.
  Use it on the deferred build; missing the interruption window fails the run.
  This tests process termination, not power loss or hardware write-cache failure.
