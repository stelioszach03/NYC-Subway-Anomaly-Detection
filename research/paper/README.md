# Forecasting Gaps in Subway Arrival Estimates

[Read the technical report](../../artifacts/platform-study/mta-scan-study.pdf) · [Reproduce the forecasts](../graph/) · [View the signal audit](../../artifacts/platform-study/scorer/)

This independent technical report has not undergone peer review. It analyzes how estimates in the feed change over time. Training and evaluation data come from the [published derived grid](../../artifacts/platform-study/inputs/).

From the repository root, use Python 3.11 or later to regenerate the two comparison tables and the daily error plot. Build with TeX Live including latexmk, newpx, sourcesanspro, microtype, titlesec and TikZ.

```sh
python research/paper/tables.py
cd research/paper
latexmk -pdf -halt-on-error -interaction=nonstopmode -outdir=build main.tex
```

The generated PDF is build/main.pdf. The tables and figure use the unrounded results in the published summary and slices. Reported differences use unrounded values before display rounding.
