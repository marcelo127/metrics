"""
Aperture-based complexity metric extraction from an RT Plan (DICOM) using pydicom.

Implements the metrics defined in:
Saroj et al., "Analysis of aperture-based complexity metrics for IMRT",
Journal of Medical Physics, Vol 50, Issue 1, Jan-Mar 2025.

Metrics computed per VMAT beam (arc):
  - Beam Area (BA)                    Eq. 1
  - Beam Modulation (BM)              Eq. 2
  - Mean Field Area (MFA)             Eq. 3
  - Mean Asymmetry Distance (MAD)
  - Small Aperture Score (SAS) at <2, <5, <20 mm leaf-gap thresholds
  - Aperture Area Variability (AAV)   Eq. 4
  - Leaf Sequence Variability (LSV)   Eq. 5
  - Modulation Complexity Score (MCS) Eq. 6

Only the RT Plan (RP) file is required -- these are purely geometric/MU
metrics derived from MLC leaf positions, jaw positions, and control-point
meterset weights. Stacked MLCX1/MLCX2 (or MLCY1/MLCY2) devices are represented
by the intersection of their geometric openings. RTSTRUCT/RTDOSE are not
needed for these metrics.
"""

import pickle
import numpy as np
import pydicom


def extract_beam_data(rp_path, beam_names=None):
    """Extract per-control-point MLC/jaw/MU/gantry data for each treatment beam.

    Parameters
    ----------
    rp_path : str
        Path to the RT Plan DICOM file.
    beam_names : list[str] or None
        If given, restrict extraction to beams with these BeamName values
        (e.g. ['CW', 'CCW'] for a 2-arc VMAT plan). If None, all beams that
        have a supported MLC device configuration and more than 2 control
        points are used
        (this filters out simple setup/static fields).

    Returns
    -------
    dict: beam_name -> dict of extracted arrays/values
    """
    rp = pydicom.dcmread(rp_path)
    return extract_beam_data_from_dataset(rp, beam_names=beam_names)


def extract_beam_data_from_dataset(rp, beam_names=None):
    """Extract per-control-point data from an already-loaded pydicom Dataset.

    This mirrors `extract_beam_data` but accepts a Dataset (useful when
    reading DICOMs from in-memory file-like objects).
    """

    # Map beam number -> planned MU (BeamMeterset), from FractionGroupSequence
    beam_mu = {}
    for rb in rp.FractionGroupSequence[0].ReferencedBeamSequence:
        if hasattr(rb, "BeamMeterset"):
            beam_mu[int(rb.ReferencedBeamNumber)] = float(rb.BeamMeterset)

    results = {}

    for beam in rp.BeamSequence:
        devices = list(beam.BeamLimitingDeviceSequence)
        device_types = [d.RTBeamLimitingDeviceType for d in devices]
        dual_layer_type = next(
            (
                base
                for base in ("MLCX", "MLCY")
                if {f"{base}1", f"{base}2"}.issubset(device_types)
            ),
            None,
        )
        if dual_layer_type is not None:
            mlc_types = [f"{dual_layer_type}1", f"{dual_layer_type}2"]
        elif "MLCX" in device_types:
            mlc_types = ["MLCX"]
        elif "MLCY" in device_types:
            mlc_types = ["MLCY"]
        else:
            continue  # skip beams with no supported MLC device
        if beam_names is not None and beam.BeamName not in beam_names:
            continue
        if len(beam.ControlPointSequence) <= 2:
            continue  # skip simple open fields

        bn = beam.BeamNumber
        if bn not in beam_mu:
            continue
        mu_total = beam_mu[bn]

        mlc_devices = {
            d.RTBeamLimitingDeviceType: d
            for d in devices
            if d.RTBeamLimitingDeviceType in mlc_types
        }
        layer_boundaries = {
            mlc_type: np.asarray(
                [float(x) for x in mlc_devices[mlc_type].LeafPositionBoundaries],
                dtype=float,
            )
            for mlc_type in mlc_types
        }
        for mlc_type, boundaries in layer_boundaries.items():
            if len(boundaries) < 2 or np.any(np.diff(boundaries) <= 0):
                raise ValueError(
                    f"Beam {beam.BeamName} has invalid leaf boundaries for {mlc_type}."
                )

        if len(mlc_types) == 1:
            leaf_boundaries = layer_boundaries[mlc_types[0]]
        else:
            # The two stacked Halcyon layers act in series. Partition the
            # transverse axis at every layer boundary, then represent the
            # transmitted geometric opening as the intersection of both
            # layers on each common strip.
            common_min = max(boundaries[0] for boundaries in layer_boundaries.values())
            common_max = min(boundaries[-1] for boundaries in layer_boundaries.values())
            if common_min >= common_max:
                raise ValueError(
                    f"Beam {beam.BeamName} has non-overlapping MLC layer boundaries."
                )
            inner_edges = [
                edge
                for boundaries in layer_boundaries.values()
                for edge in boundaries
                if common_min < edge < common_max
            ]
            leaf_boundaries = np.unique(
                np.asarray([common_min, *inner_edges, common_max], dtype=float)
            )

        leaf_widths = np.diff(leaf_boundaries)
        n_leaves = len(leaf_widths)

        cps = beam.ControlPointSequence
        cum_weight, mlc_positions, gantry_angles, dose_rates = [], [], [], []

        last_layer_positions = {mlc_type: None for mlc_type in mlc_types}
        last_dose_rate = getattr(beam, "DoseRateSet", None)
        for cp in cps:
            cum_weight.append(float(cp.CumulativeMetersetWeight))
            ga = cp.get("GantryAngle", None)
            gantry_angles.append(float(ga) if ga is not None else None)

            cp_dose_rate = cp.get("DoseRateSet", None)
            if cp_dose_rate is not None:
                last_dose_rate = float(cp_dose_rate)
            dose_rates.append(
                float(last_dose_rate) if last_dose_rate is not None else None
            )

            layer_positions = dict(last_layer_positions)
            if "BeamLimitingDevicePositionSequence" in cp:
                for d in cp.BeamLimitingDevicePositionSequence:
                    mlc_type = d.RTBeamLimitingDeviceType
                    if mlc_type in mlc_types:
                        n_layer_leaves = len(layer_boundaries[mlc_type]) - 1
                        pos = np.asarray([float(x) for x in d.LeafJawPositions])
                        if len(pos) != 2 * n_layer_leaves:
                            raise ValueError(
                                f"Beam {beam.BeamName} has {len(pos)} positions for "
                                f"{mlc_type}; expected {2 * n_layer_leaves}."
                            )
                        layer_positions[mlc_type] = (
                            pos[:n_layer_leaves],
                            pos[n_layer_leaves:],
                        )

            if any(layer_positions[mlc_type] is None for mlc_type in mlc_types):
                # An MLC position must be present at the first control point;
                # later omitted positions are carried forward per layer.
                raise ValueError(
                    f"Beam {beam.BeamName} is missing initial MLC positions."
                )
            elif len(mlc_types) == 1:
                mlc = layer_positions[mlc_types[0]]
            else:
                mlc = _combine_mlc_layer_positions(
                    layer_boundaries, layer_positions, leaf_boundaries
                )
            mlc_positions.append(mlc)
            last_layer_positions = layer_positions

        cum_weight = np.array(cum_weight)
        mu_per_cp = np.diff(cum_weight) * mu_total  # MU delivered in each segment

        results[beam.BeamName] = dict(
            beam_number=bn,
            mu_total=mu_total,
            n_cp=len(cps),
            n_leaves=n_leaves,
            leaf_widths=leaf_widths,
            gantry_angles=gantry_angles,
            gantry_rotation_direction=getattr(beam, "GantryRotationDirection", None),
            dose_rates=dose_rates,
            mlc_positions=mlc_positions,   # list of (left[n], right[n]) per CP
            mu_per_cp=mu_per_cp,           # MU per segment (length n_cp - 1)
        )

    return results


def _combine_mlc_layer_positions(layer_boundaries, layer_positions, common_boundaries):
    """Return the intersection of stacked MLC layers on common leaf strips."""
    strip_centers = (common_boundaries[:-1] + common_boundaries[1:]) / 2.0
    combined_left = np.full(len(strip_centers), -np.inf, dtype=float)
    combined_right = np.full(len(strip_centers), np.inf, dtype=float)

    for mlc_type, boundaries in layer_boundaries.items():
        leaf_indices = np.searchsorted(boundaries, strip_centers, side="right") - 1
        if np.any(leaf_indices < 0) or np.any(leaf_indices >= len(boundaries) - 1):
            raise ValueError(f"Common MLC strips fall outside {mlc_type} boundaries.")
        left, right = layer_positions[mlc_type]
        combined_left = np.maximum(combined_left, left[leaf_indices])
        combined_right = np.minimum(combined_right, right[leaf_indices])

    return combined_left, combined_right


def compute_metrics(
    beam_data, edge_c1=1.0, edge_c2=1.0, edge_scaling=1.0, c_mlc=5.0
):
    """Compute aperture metrics, including the edge metric from the supplied formula.

    ``edge_c1`` and ``edge_c2`` weight leaf ends and leaf sides. ``edge_scaling``
    is the global factor C used to convert M into the edge penalty P.
    """
    summary = {}
    plan_leaf_travel = []
    plan_irregularity_num = 0.0
    plan_mu_total = 0.0

    for beam_name, r in beam_data.items():
        n_leaves = r["n_leaves"]
        leaf_widths = r["leaf_widths"]
        n_cp = r["n_cp"]
        mlc_positions = r["mlc_positions"]
        mu_per_cp = r["mu_per_cp"]
        mu_total = r["mu_total"]
        gantry_angles = r.get("gantry_angles", [None] * n_cp)
        dose_rates = r.get("dose_rates", [None] * n_cp)
        rotation_direction = r.get("gantry_rotation_direction")

        # Aperture area at each control point
        AA = np.zeros(n_cp)
        for i in range(n_cp):
            left, right = mlc_positions[i]
            gap = np.clip(right - left, 0, None)
            AA[i] = np.sum(gap * leaf_widths)

        seg_AA = (AA[:-1] + AA[1:]) / 2.0  # average area over each segment

        # Beam Area (Eq. 1)
        BA = np.sum(mu_per_cp * seg_AA) / mu_total

        # Union of aperture area (max gap per leaf, over the whole arc)
        max_gap_per_leaf = np.zeros(n_leaves)
        for i in range(n_cp):
            left, right = mlc_positions[i]
            gap = np.clip(right - left, 0, None)
            max_gap_per_leaf = np.maximum(max_gap_per_leaf, gap)
        union_area = np.sum(max_gap_per_leaf * leaf_widths)

        # Beam Modulation (Eq. 2)
        BM = 1 - (np.sum(mu_per_cp * seg_AA) / (mu_total * union_area)) if union_area > 0 else np.nan

        # Mean Field Area (Eq. 3) -- MU-weighted mean segment area
        MFA = np.sum(seg_AA * mu_per_cp) / mu_total

        # Small Aperture Score at given leaf-gap threshold (mm)
        def sas(threshold):
            num = 0.0
            for i in range(n_cp - 1):
                left, right = mlc_positions[i]
                gap = np.clip(right - left, 0, None)
                open_leaves = gap > 0
                if open_leaves.sum() == 0:
                    continue
                frac_small = np.sum((gap < threshold) & open_leaves) / open_leaves.sum()
                num += mu_per_cp[i] * frac_small
            return num / mu_total

        SAS2, SAS5, SAS20 = sas(2), sas(5), sas(20)

        # Closed Leaf Score and Cross-Axis Score, MU-weighted over CP intervals.
        # Implement the supplied equations literally: CLS counts positive gaps;
        # CAS counts open gaps wider than the configurable C_MLC threshold.
        cls_num = 0.0
        cas_num = 0.0
        for i in range(n_cp - 1):
            left, right = mlc_positions[i]
            gap = np.clip(right - left, 0, None)
            open_leaves = gap > 0
            open_count = int(np.count_nonzero(open_leaves))
            cls_num += mu_per_cp[i] * (open_count / n_leaves if n_leaves else 0.0)
            cas_num += mu_per_cp[i] * (
                np.count_nonzero(gap > c_mlc) / open_count if open_count else 0.0
            )
        CLS = cls_num / mu_total if mu_total > 0 else np.nan
        CAS = cas_num / mu_total if mu_total > 0 else np.nan

        # Mean Asymmetry Distance: MU-weighted mean |center of open leaf pairs| from CAX
        mad_num = mad_den = 0.0
        for i in range(n_cp - 1):
            left, right = mlc_positions[i]
            gap = np.clip(right - left, 0, None)
            open_leaves = gap > 0
            if open_leaves.sum() == 0:
                continue
            center = (left + right) / 2.0
            seg_mad = np.mean(np.abs(center[open_leaves]))
            mad_num += mu_per_cp[i] * seg_mad
            mad_den += mu_per_cp[i]
        MAD = mad_num / mad_den if mad_den > 0 else np.nan

        # VMAT MCS: calculate AAV and LSV at each control point, then combine
        # the means for each adjacent-CP interval using that interval's MU share.
        AAV_cp = np.zeros(n_cp)
        LSV_cp = np.zeros(n_cp)
        for cp_index, (left, right) in enumerate(mlc_positions):
            gap = np.clip(right - left, 0, None)
            AAV_cp[cp_index] = (
                np.sum(gap * leaf_widths) / union_area if union_area > 0 else 0.0
            )

            def lsv_bank_at_cp(positions):
                position_range = np.max(positions) - np.min(positions)
                if n_leaves <= 1 or position_range <= 0:
                    return 1.0
                adjacent_variation = np.sum(np.abs(np.diff(positions)))
                return np.clip(
                    1.0 - adjacent_variation / ((n_leaves - 1) * position_range),
                    0.0,
                    1.0,
                )

            LSV_cp[cp_index] = (
                lsv_bank_at_cp(left) * lsv_bank_at_cp(right)
            )

        interval_AAV = (AAV_cp[:-1] + AAV_cp[1:]) / 2.0
        interval_LSV = (LSV_cp[:-1] + LSV_cp[1:]) / 2.0
        edge_metric_num = 0.0
        alpo_num = 0.0
        leaf_motion_num = 0.0
        leaf_velocity_num = 0.0
        leaf_velocity_mu = 0.0
        leaf_travel_segments = []
        beam_irregularity_num = 0.0
        dynamic_changes = []

        reference_opening = max(
            np.max(np.clip(right - left, 0, None))
            for left, right in mlc_positions
        )

        def aperture_edge_lengths(gap):
            """Return leaf-end (x) and leaf-side (y) lengths in mm."""
            open_leaves = gap > 0
            if not open_leaves.any():
                return 0.0, 0.0

            # x: two leaf ends per open leaf. y: the outer sides and all
            # exposed step sides between neighboring leaves.
            x_length = 2.0 * np.sum(leaf_widths[open_leaves])
            y_length = gap[0] + gap[-1] + np.sum(np.abs(np.diff(gap)))
            return x_length, y_length

        for i in range(n_cp - 1):
            left_i, right_i = mlc_positions[i]
            left_j, right_j = mlc_positions[i + 1]
            gap_i = np.clip(right_i - left_i, 0, None)
            gap_j = np.clip(right_j - left_j, 0, None)
            leaf_motion = np.sum(np.abs(left_j - left_i) + np.abs(right_j - right_i))
            leaf_motion_num += mu_per_cp[i] * leaf_motion
            leaf_travel_segments.append(leaf_motion / (2.0 * n_leaves))
            interval_rate = dose_rates[i]
            if (
                mu_per_cp[i] > 0
                and interval_rate is not None
                and np.isfinite(interval_rate)
                and interval_rate > 0
                and n_leaves > 0
            ):
                # DoseRateSet is MU/min; interval duration is therefore minutes.
                interval_time_min = mu_per_cp[i] / interval_rate
                mean_abs_leaf_velocity = leaf_motion / (2.0 * n_leaves * interval_time_min)
                leaf_velocity_num += mu_per_cp[i] * mean_abs_leaf_velocity
                leaf_velocity_mu += mu_per_cp[i]
            if reference_opening > 0:
                dynamic_changes.append(np.mean(np.abs(gap_j - gap_i)) / reference_opening)
            else:
                dynamic_changes.append(0.0)
            # Edge metric, M = sum(W_i * (C1*x_i + C2*y_i) / A_i).
            # Segment geometry is the mean of its two control-point apertures.
            x_i, y_i = aperture_edge_lengths(gap_i)
            x_j, y_j = aperture_edge_lengths(gap_j)
            seg_x = (x_i + x_j) / 2.0
            seg_y = (y_i + y_j) / 2.0
            seg_perimeter = seg_x + seg_y
            seg_area = (AA[i] + AA[i + 1]) / 2.0
            if seg_area > 0:
                edge_metric_num += mu_per_cp[i] * (
                    edge_c1 * seg_x + edge_c2 * seg_y
                ) / seg_area
                segment_irregularity = seg_perimeter ** 2 / (4.0 * np.pi * seg_area)
                beam_irregularity_num += mu_per_cp[i] * segment_irregularity

            # Average Leaf Pair Opening (ALPO): MU-weighted mean gap across open leaf pairs
            open_leaves_i = gap_i > 0
            if open_leaves_i.sum() > 0:
                alpo_seg = np.mean(gap_i[open_leaves_i])
                alpo_num += mu_per_cp[i] * alpo_seg

        AAV_arr = interval_AAV
        LSV_avg = interval_LSV
        MCS = (
            np.sum(AAV_arr * LSV_avg * mu_per_cp) / mu_total
            if mu_total > 0 else np.nan
        )

        # Aperture Dynamic Entropy: normalized entropy of five equal-width
        # bins of normalized aperture changes, combined with MU-weighted change.
        dynamic_changes_arr = np.array(dynamic_changes)
        dynamic_change_mu = (
            np.sum(dynamic_changes_arr * mu_per_cp) / mu_total
            if mu_total > 0 else 0.0
        )
        dynamic_change_max = dynamic_changes_arr.max(initial=0.0)
        if dynamic_change_max > 0 and len(dynamic_changes_arr) > 0:
            bin_edges = np.linspace(0.0, dynamic_change_max, 6)
            counts, _ = np.histogram(dynamic_changes_arr, bins=bin_edges)
            probabilities = counts[counts > 0] / len(dynamic_changes_arr)
            dynamic_entropy = (
                -np.sum(probabilities * np.log(probabilities)) / np.log(5)
            )
            dynamic_entropy = max(0.0, float(dynamic_entropy))
        else:
            dynamic_entropy = 0.0
        aperture_dynamic_entropy = dynamic_entropy * dynamic_change_mu

        # finalize additional metrics
        EdgeMetric = edge_metric_num / mu_total if mu_total > 0 else np.nan
        EdgePenalty = edge_scaling * EdgeMetric
        AverageLP = alpo_num / mu_total if mu_total > 0 else np.nan
        MeanLeafTravel = (
            float(np.mean(leaf_travel_segments)) if leaf_travel_segments else np.nan
        )
        MLCvelo = (
            leaf_velocity_num / leaf_velocity_mu if leaf_velocity_mu > 0 else np.nan
        )
        BeamIrregularity = (
            beam_irregularity_num / mu_total if mu_total > 0 else np.nan
        )

        # The supplied MDR definition uses absolute deviations from the mean
        # control-point dose rate, normalized by total gantry travel in degrees.
        valid_rates = np.array(
            [np.nan if rate is None else float(rate) for rate in dose_rates],
            dtype=float,
        )
        mdr = np.nan
        has_complete_rates = np.isfinite(valid_rates).all()
        has_complete_angles = (
            len(gantry_angles) == len(valid_rates)
            and all(angle is not None for angle in gantry_angles)
        )
        if (
            has_complete_rates
            and has_complete_angles
            and np.any(valid_rates > 0)
        ):
            rate_reference = np.nanmean(valid_rates)
            arc_distances = []
            for previous_angle, current_angle in zip(gantry_angles[:-1], gantry_angles[1:]):
                if rotation_direction == "CW":
                    distance = (previous_angle - current_angle) % 360.0
                elif rotation_direction == "CC":
                    distance = (current_angle - previous_angle) % 360.0
                else:
                    difference = abs(current_angle - previous_angle) % 360.0
                    distance = min(difference, 360.0 - difference)
                arc_distances.append(distance)
            arc_length = np.nansum(arc_distances)
            if arc_length > 0:
                mdr = np.nansum(np.abs(valid_rates - rate_reference)) / arc_length

        plan_leaf_travel.append(MeanLeafTravel)
        plan_irregularity_num += beam_irregularity_num
        plan_mu_total += mu_total
        # normalize leaf motion by (mu_total * union_area) to get a dimensionless factor
        norm_leaf_motion = leaf_motion_num / (mu_total * union_area + 1e-9) if mu_total > 0 else 0.0
        # Dynamic complexity (DCMI) -- combine MCS and normalized leaf motion
        DCMI = MCS * norm_leaf_motion

        summary[beam_name] = dict(
            MU=mu_total, n_cp=n_cp,
            BA_mm2=BA, BM=BM, MFA_mm2=MFA, MAD_mm=MAD,
            SAS_lt2mm=SAS2, SAS_lt5mm=SAS5, SAS_lt20mm=SAS20,
            CLS=CLS, CAS=CAS, C_MLC_mm=c_mlc,
            mean_AAV=AAV_arr.mean(), mean_LSV=LSV_avg.mean(),
            MCS=MCS, union_area_mm2=union_area,
            EdgeMetric=EdgeMetric, EdgePenalty=EdgePenalty,
            AverageLP=AverageLP, DCMI=DCMI,
            MeanLeafTravel_mm=MeanLeafTravel,
            MLCvelo_mm_per_min=MLCvelo,
            MeanDoseRateVariation=mdr,
            BeamIrregularity=BeamIrregularity,
            DynamicEntropy=dynamic_entropy,
            DynamicApertureChange=dynamic_change_mu,
            ADE=aperture_dynamic_entropy,
        )

    plan_leaf_travel = [value for value in plan_leaf_travel if np.isfinite(value)]
    plan_mlt = float(np.mean(plan_leaf_travel)) if plan_leaf_travel else np.nan
    plan_pi = plan_irregularity_num / plan_mu_total if plan_mu_total > 0 else np.nan
    for metrics in summary.values():
        metrics["Plan_MLT_mm"] = plan_mlt
        metrics["Plan_PI"] = plan_pi

    return summary


if __name__ == "__main__":
    RP_PATH = "user-data/uploads/RP.1.2.246.352.221.5202300246109785764.5200892249185658008.dcm"

    beam_data = extract_beam_data(RP_PATH, beam_names=["CW", "CCW"])
    metrics = compute_metrics(beam_data)

    for name, m in metrics.items():
        print(f"\n=== Beam: {name} ===")
        for k, v in m.items():
            print(f"  {k:15s}: {v:.4f}" if isinstance(v, float) else f"  {k:15s}: {v}")
