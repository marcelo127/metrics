# Aperture Complexity Metrics — Streamlit UI

This small app provides a single-page Streamlit UI to upload multiple RT Plan DICOM files (.dcm), compute aperture-based complexity metrics, and download an Excel summary.

Quick start

1. Create a virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

2. Run the Streamlit app:

```powershell
streamlit run streamlit_app.py
```

Usage

- Upload multiple `.dcm` RT Plan files using the file picker.
- The app will process files sequentially and provide a downloadable `aperture_metrics_summary.xlsx` workbook containing a `Summary` sheet.

Edge metric

The edge metric follows the supplied formula:

`M = sum(Wi * (C1*xi + C2*yi) / Ai)` and `P = C * M`

`Ai` is aperture area in mm^2, `xi` is exposed leaf-end length in mm, `yi` is exposed leaf-side length in mm, and `Wi` is the MU-delivered segment weight. `C1`, `C2`, and `C` are configurable in the Streamlit sidebar and default to 1.0. The exported `M` and `P` values have units of 1/mm when the constants are dimensionless.

The Streamlit sidebar also exposes `C_MLC` (default 5 mm), the opening threshold used by the Cross-Axis Score (CAS). The workbook includes CLS and CAS, plus MLC leaf velocity (MLCvelo) as an MU-weighted mean absolute speed in mm/min. MLCvelo estimates each interval's duration from its MU and the starting control point's dose rate; it is blank when usable dose-rate data is unavailable.

Output units

- MU: monitor units
- BA, MFA, and UAA: mm^2
- MAD and ALPO: mm
- Edge M and P: 1/mm
- BM, MCS, and DCMI: dimensionless
- ADE: normalized dynamic aperture entropy, dimensionless

Dynamic aperture entropy

The exported ADE value is `H_dynamic * D_MU`, where `H_dynamic` is the normalized
Shannon entropy of five equal-width bins of normalized aperture changes between
successive control points, and `D_MU` is the MU-weighted mean normalized change.
The intermediate `H_dynamic` and `D_MU` values are also returned by
`compute_metrics` as `DynamicEntropy` and `DynamicApertureChange`.

Notes

- The app processes files in-memory and is designed for many small files (user indicated ~<5 MB each). For very large uploads or heavy concurrency, adjust to use temporary storage.
- Additional metrics (Edge metrics, DCMI/VCM) can be added to the processing pipeline; please confirm which to prioritize.
