# Historical research inputs

These features were calculated by the project from New York City subway trip updates obtained from the [Metropolitan Transportation Authority (MTA) real-time feeds](https://www.mta.info/developers). The repository hosts an independent historical analysis. MTA does not sponsor, endorse or certify it. Its results may be incomplete, inaccurate or delayed. Do not rely on this historical sample for travel decisions. The [MTA data feed terms and conditions](https://www.mta.info/developers/terms-and-conditions) apply separately from the repository's software license. No MTA logo, map, raw feed body or trip record is bundled here.

## Included files

- [graph.npz](graph.npz) contains 70 days of five-minute UTC timestamps and **derived spacing in seconds** for 214 route/platform combinations. The project calculated spacing as the difference between the two earliest future arrival estimates for distinct trips at the same platform within one hour. These features cannot recover the absolute arrival times. The forecast target is the future value of this same quantity.
- [links.json](links.json) contains 350 observed directed stop transitions with counts aggregated over October 5 and 6, 2026. Its two SHA-256 digests identify the project's original daily Parquet exports. Counts include repeated feed observations of the same service. They are not counts of trains or passengers.

The public identifiers are route codes and GTFS platform codes only. No source credentials, vehicle identities, individual trip identifiers, user records, free-text notices, endpoint logs or database files enter these files. This archive contains derived analysis variables only. It cannot be used to verify the original feed bytes without separate access to the source collection.

## Array contract

Load with NumPy and disable pickle deserialization. The file stores only the arrays below. All timestamps are Unix seconds in UTC. The first timestamp is October 5, 2026 at 00:00. The end is December 14, 2026 at 00:00, exclusive.

| Key | Layout | Interpretation |
|---|---|---|
| ts | 20,160 int64 | Five-minute grid, including empty bins |
| spacing | 20,160 × 214 float32 | Gap in whole seconds, NaN if missing |
| mask | 20,160 × 214 boolean | True for an eligible gap, including zero |
| node_id | 214 strings | Route and platform joined by a colon |
| route, station, direction | 214 strings each | Public route, platform ID, N/S suffix |
| edge_index | 2 × 208 int64 | Source and destination indices in node order |
| train_end, val_end, calibration_end | int64 scalars | Exclusive boundaries at November 16, 23 and 30 UTC |

Among 4,314,240 possible node snapshots, 4,129,518 gaps were present and 184,722 were missing. There were 821 genuine zero gaps. The source filter required complete fresh coverage of eight trip feeds in each retained bin and receipt of the selected polls by the end of that bin. Training coverage of at least 70% determined the platform set. A directed link needed at least 100 observations and at least 10% of outgoing transitions at its origin among all candidates on that route. These conditions yield 208 links with no isolated retained nodes.

## Integrity and provenance

| Item | SHA-256 |
|---|---|
| graph.npz file | 600d1534cad8572bfc55f5627cf82a575f70fcb96943bf72a4aee1c49bdf8509 |
| links.json file | 3ac50b1e878e645305d52d223081b18cb0d9fcd063078cf1f99b99af2bf42e31 |
| Ordered array bytes | 82d25d442048440b8caac02180b6d4494f89cff97698c72167e3e06b2526ce28 |

From the repository root run the following with Python 3.12 and NumPy.

~~~sh
python -m research.graph.inputs artifacts/platform-study/inputs
python -m research.graph.reproduce artifacts/platform-study
~~~

The [CPU reproduction guide](../../../research/graph/README.md) covers inference, calibration, interval checks, risk estimation and optional fitting. Data derivation is documented in the [window builder](../../../worker/temporal_features.py), [historical export](../../../research/monitor/export_graph.py) and [array construction](../../../research/monitor/build_graph.py).
