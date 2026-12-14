"""Create the TeX tables and the daily error chart from the published study."""

import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
STUDY = HERE.parents[1] / "artifacts" / "platform-study"
d = json.loads((STUDY / "graph-summary.json").read_text())
results = d["horizons_minutes"]
data = {
    (row["slice_type"], row["slice_value"], row["model"], row["horizon_minutes"]): row
    for row in csv.DictReader((STUDY / "graph-slices.csv").open())
}
methods = dict(
    zip(
        d["models"],
        [
            "Last gap",
            "Previous day",
            "Previous week",
            "Last gap and previous day, equal weights",
            "Historical half-hour median",
            "Temporal convolution",
            "STGCN variant",
            "Diffusion GRU",
            "Fixed Graph WaveNet",
            "Adaptive Graph WaveNet",
        ],
        strict=True,
    )
)
assert list(methods)[-1] == "graph_wavenet"
end = r" \\"  # TeX row end


def save(file, lines):
    (HERE / (file + ".tex")).write_text("\n".join(lines) + "\n")


def result_rows():
    for k, name in methods.items():
        row = [name] + [f"{results[h]['models'][k][m]:.2f}" for m in ("validation_mae", "mae") for h in ("15", "30")]
        if k == "graph_wavenet":
            row = [r"\textbf{" + v + "}" for v in row]
        yield " & ".join(row) + end


def route_rows():
    for r in d["routes"]:
        row = [r]
        for h in ("15", "30"):
            a, b = (data["route", r, m, h] for m in ("historical", "graph_wavenet"))
            assert a["n"] == b["n"]
            row.extend([f"{int(a['n']):,}", f"{float(a['mae']):.2f}", f"{float(b['mae']):.2f}"])
        yield " & ".join(row) + end


def draw():
    dates = sorted({t for kind, t, _, _ in data if kind == "date_utc"})
    assert len(dates) == 14
    for x, t in enumerate(dates):
        for delta, h, color in ((-0.15, "15", "sea"), (0.15, "30", "rust")):
            a, b = (float(data["date_utc", t, m, h]["mae"]) for m in ("historical", "graph_wavenet"))
            yield rf"\fill[{color}] ({x + delta - 0.13},0) rectangle ({x + delta + 0.13},{b - a:.4f});"
        yield rf"\node[below] at ({x},-48) {{{int(t[-2:])}}};"


save("methods", result_rows())
save("routes", route_rows())
save("chart", draw())
