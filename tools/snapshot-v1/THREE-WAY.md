# Windows V1 comparison: stock, four PRs, revised deferred writes

All 36 disposable databases recovered. **23 runs passed the stricter
zero-error criterion**. The comparator exited nonzero in both batches:
12 stock runs logged compression failures and one corrected run had three
HTTP 504s. This was not an early exit.

| Build | Clean runs | Snapshot / segment compression errors | Confirmed writes recovered | Timed out / recovered |
|---|---:|---:|---:|---:|
| Stock | 0/12 | 24 / 12 | 2,216 | 1 / 1 |
| Four PRs | 11/12 | 0 / 0 | 2,263 | 3 / 3 |
| Revised | 12/12 | 0 / 0 | 4,059 | 0 / 0 |

One stock run had both a timeout and compression failures. Receipt IDs were
not retried. Probe counts depend on how long each capture lasted; they are
not a throughput comparison. Each restart checked the saved offset, every
payload, the updated sentinel and receipt IDs.

## Final capture per run

Each cell is the median of three **maximum** HTTP latencies in milliseconds,
read / write response. Responses include timeouts. These are neither server
lock measurements nor percentiles of pooled requests.

| Profile | Stock | Four PRs | Revised |
|---|---:|---:|---:|
| Pages, 72,000 rows | 423 / 423 | 366 / 366 | 42 / 41 |
| Small, 6,144 rows | 1,707 / 1,707 | 1,708 / 1,708 | 13 / 19 |
| Objects, 73,093 objects | 30,641 / 30,641 | 34,848 / 34,848 | 91 / 79 |
| Bytes, 2,200 MiB | 6,323 / 5,002 | 3,318 / 3,318 | 2,012 / 2,012 |

- The page-heavy final snapshots hardlinked 1 object on stock versus 580
  on both patched builds in every trial. The PRs improved reuse but left
  synchronous operations under the lock.
- For 73,093 objects the revised read peaks were 77.44, 96.73 and 90.61 ms.
  The lock lasted 49–51 ms, with zero inline operations, even though total
  captures lasted 48–53 seconds. The four-PR read peaks ranged from 30.16
  to 53.85 seconds. Variability precludes concluding the PRs caused a slowdown.
- At 2,200 MiB the revised build handled 4,728 objects inline in each run.
  Locks lasted 1.94–2.01 seconds; peak reads were 2.01, 1.95 and 3.00 seconds.
  The shared memory limit still matters. A revised pages run also peaked at
  623 ms despite a 66 ms lock. Lock duration alone does not predict latency.

## Reproduction and limitations

Use the [runner instructions](README.md#three-way-runs). All builds used
SpacetimeDB v2.19.0 (`204c032b3fd616d2705b71e1974a02a123fbd969`), Rust
1.101.0, `link.exe`, `CARGO_PROFILE_RELEASE_LTO=off`,
`CARGO_PROFILE_RELEASE_DEBUG=0` and
`cargo +stable build --locked --release -p spacetimedb-standalone -j 12`.
The parent of the first experiment commit is stock v2.19.0. Build that,
then the first commit (corrected), then the second (revised). The third commit
adds this standalone benchmark only. The first commit combines these PR diffs:

| PR | Head |
|---|---|
| [6933](https://github.com/clockworklabs/SpacetimeDB/pull/6933) | `98e3e6fa6209c2d5980115831f7851ac632d6629` |
| [6934](https://github.com/clockworklabs/SpacetimeDB/pull/6934) | `ca2d14d5a30e3bc455d40b9fee1cdbcc62e55072` |
| [6935](https://github.com/clockworklabs/SpacetimeDB/pull/6935) | `7ef0739d3af140ea0e71e1159c4c7a0a9f48def2` |
| [6936](https://github.com/clockworklabs/SpacetimeDB/pull/6936) | `fee2c0f700e00fa7532fc4b75c84c4406124a26d` |

The second commit adds [deferred writes](../../crates/snapshot/src/deferred.rs) and
charges requested vector capacity against the shared 1 GiB staging budget
instead of using a 65,536-object ceiling. This is not an RSS limit. No manual
trigger patch was included. The revised snapshot suite passed 18 unit and
3 integration tests.

[Windows measurements](windows.jsonl) contain one JSON object per run, with
header, captures and recovery summary. The first batch covered pages and small;
the second covered objects and bytes. The second batch used fresh builds from the same sources
and settings, not byte-identical binaries. The harness checked hashes within
each batch, and matched row and object counts across variants. The live game
services were stopped during the first objects trial. This Windows 11 NTFS
host was not dedicated; three trials cannot isolate cache or disk load effects.
No Linux, macOS, multiplayer, power-loss or multi-database testing in this matrix.
