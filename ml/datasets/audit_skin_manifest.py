"""Aggregate-only audit for skin-image dataset manifests.

Expected CSV columns:
- image_id: non-identifying image key
- image_path: path relative to --image-root
- label: dataset-provided class label
Optional:
- lesion_id: non-identifying lesion grouping key
- patient_id: pseudonymous patient grouping key

The report deliberately excludes raw identifiers and paths. This is a research intake tool,
not a clinical validation or license review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import pandas as pd
from PIL import Image, ImageOps, UnidentifiedImageError


REQUIRED_COLUMNS = {"image_id", "image_path", "label"}
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "BMP", "TIFF"}


def _safe_group_summary(frame: pd.DataFrame, column: str) -> dict[str, Any]:
    values = frame[column].fillna("").astype(str).str.strip()
    nonblank = values[values.ne("")]
    return {
        "blank_rows": int(values.eq("").sum()),
        "unique_groups": int(nonblank.nunique()),
    }


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Hash image content incrementally so large datasets do not exhaust memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _difference_hash(path: Path) -> int:
    """Build a 64-bit difference hash for conservative near-duplicate screening."""
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("L").resize(
            (9, 8), Image.Resampling.LANCZOS
        )
        pixels = image.tobytes()
    value = 0
    for row in range(8):
        offset = row * 9
        for column in range(8):
            value = (value << 1) | int(pixels[offset + column] > pixels[offset + column + 1])
    return value


def _near_duplicate_summary(
    hashes: list[int], *, distance_threshold: int, max_comparisons: int,
    input_truncated: bool = False,
) -> dict[str, Any]:
    """Find connected candidate groups with a bounded pairwise Hamming scan."""
    parent = list(range(len(hashes)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    comparisons = 0
    matched_pairs = 0
    comparison_limit_reached = False
    for left in range(len(hashes)):
        for right in range(left + 1, len(hashes)):
            if comparisons >= max_comparisons:
                comparison_limit_reached = True
                break
            comparisons += 1
            if (hashes[left] ^ hashes[right]).bit_count() <= distance_threshold:
                matched_pairs += 1
                left_root, right_root = find(left), find(right)
                if left_root != right_root:
                    parent[right_root] = left_root
        if comparison_limit_reached:
            break
    complete = not input_truncated and not comparison_limit_reached

    group_sizes: dict[int, int] = defaultdict(int)
    for index in range(len(hashes)):
        group_sizes[find(index)] += 1
    groups = [size for size in group_sizes.values() if size > 1]
    return {
        "scan_complete": complete,
        "images_hashed": len(hashes),
        "pair_comparisons": comparisons,
        "candidate_pairs": matched_pairs,
        "candidate_groups": len(groups),
        "images_in_candidate_groups": sum(groups),
        "distance_threshold": distance_threshold,
        "comparison_limit": max_comparisons,
        "method": "64-bit difference hash; candidates require human review",
    }


def audit_skin_manifest(
    manifest_path: Path,
    image_root: Path,
    inspect_images: bool = True,
    inspect_near_duplicates: bool = False,
    near_duplicate_distance_threshold: int = 6,
    near_duplicate_max_comparisons: int = 1_000_000,
    near_duplicate_max_images: int = 2_000,
) -> dict[str, Any]:
    """Audit metadata, grouping, file availability, decoding and duplicate content."""
    if isinstance(near_duplicate_distance_threshold, bool) or not isinstance(
        near_duplicate_distance_threshold, int
    ) or not 0 <= near_duplicate_distance_threshold <= 64:
        raise ValueError("near_duplicate_distance_threshold must be an integer from 0 to 64")
    if isinstance(near_duplicate_max_comparisons, bool) or not isinstance(
        near_duplicate_max_comparisons, int
    ) or near_duplicate_max_comparisons < 1:
        raise ValueError("near_duplicate_max_comparisons must be a positive integer")
    if isinstance(near_duplicate_max_images, bool) or not isinstance(
        near_duplicate_max_images, int
    ) or near_duplicate_max_images < 1:
        raise ValueError("near_duplicate_max_images must be a positive integer")
    if inspect_near_duplicates and not inspect_images:
        raise ValueError("near-duplicate screening requires image inspection")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest does not exist: {manifest_path}")
    if not image_root.is_dir():
        raise NotADirectoryError(f"Image root does not exist: {image_root}")

    frame = pd.read_csv(manifest_path)
    missing = REQUIRED_COLUMNS - set(frame.columns)
    if missing:
        raise ValueError(f"Manifest is missing required columns: {sorted(missing)}")

    frame = frame.copy()
    for column in ("image_id", "image_path", "label"):
        frame[column] = frame[column].fillna("").astype(str).str.strip()

    report: dict[str, Any] = {
        "manifest_file_name": manifest_path.name,
        "row_count": int(len(frame)),
        "column_count": int(len(frame.columns)),
        "blank_image_id_rows": int(frame["image_id"].eq("").sum()),
        "blank_image_path_rows": int(frame["image_path"].eq("").sum()),
        "blank_label_rows": int(frame["label"].eq("").sum()),
        "duplicate_image_id_rows": int(frame["image_id"].duplicated().sum()),
        "duplicate_path_rows": int(frame["image_path"].duplicated().sum()),
        "class_counts": {
            str(label): int(count)
            for label, count in frame.loc[frame["label"].ne(""), "label"]
            .value_counts().items()
        },
        "class_count": int(frame.loc[frame["label"].ne(""), "label"].nunique()),
    }

    for group_column in ("patient_id", "lesion_id"):
        if group_column in frame.columns:
            report[group_column] = _safe_group_summary(frame, group_column)
            # Lesion identifiers are often scoped to a patient rather than globally
            # unique. Use the composite patient/lesion key to avoid merging unrelated
            # lesions that happen to share the same local identifier.
            group_key_columns = [group_column]
            if group_column == "lesion_id" and "patient_id" in frame.columns:
                group_key_columns.insert(0, "patient_id")
            normalized_keys = frame[group_key_columns].fillna("").astype(str).apply(
                lambda column: column.str.strip()
            )
            valid_mask = normalized_keys.ne("").all(axis=1) & frame["label"].ne("")
            valid = frame.loc[valid_mask, group_key_columns + ["label"]].copy()
            group_counts = valid.groupby(group_key_columns, dropna=False)["label"].nunique()
            report[group_column]["unique_groups"] = int(
                valid[group_key_columns].drop_duplicates().shape[0]
            )
            report[group_column]["groups_with_multiple_labels"] = int(
                (group_counts > 1).sum()
            )
            report[group_column]["unique_groups_per_class"] = {
                str(label): int(
                    valid.loc[valid["label"].eq(label), group_key_columns]
                    .drop_duplicates()
                    .shape[0]
                )
                for label in sorted(valid["label"].unique())
            }

    missing_files = 0
    unsafe_paths = 0
    decode_failures = 0
    unsupported_formats = 0
    zero_dimension_images = 0
    image_hashes: dict[str, list[tuple[int, str]]] = defaultdict(list)
    perceptual_hashes: list[int] = []
    near_duplicate_images_skipped = 0

    root = image_root.resolve()
    for index, row in frame.iterrows():
        relative = row["image_path"]
        if not relative:
            missing_files += 1
            continue

        candidate = (root / relative).resolve()
        if candidate != root and root not in candidate.parents:
            unsafe_paths += 1
            continue
        if not candidate.is_file():
            missing_files += 1
            continue

        if not inspect_images:
            continue

        try:
            digest = _sha256_file(candidate)
            image_hashes[digest].append((int(index), row["label"]))
            with Image.open(candidate) as image:
                image_format = image.format
                width, height = image.size
                image.verify()
            if inspect_near_duplicates:
                if len(perceptual_hashes) < near_duplicate_max_images:
                    perceptual_hashes.append(_difference_hash(candidate))
                else:
                    near_duplicate_images_skipped += 1
            if image_format not in ALLOWED_FORMATS:
                unsupported_formats += 1
            if width <= 0 or height <= 0:
                zero_dimension_images += 1
        except (OSError, UnidentifiedImageError, ValueError):
            decode_failures += 1

    report["file_integrity"] = {
        "missing_files": missing_files,
        "unsafe_paths_rejected": unsafe_paths,
        "decode_failures": decode_failures,
        "unsupported_formats": unsupported_formats,
        "zero_dimension_images": zero_dimension_images,
        "inspection_performed": bool(inspect_images),
    }

    duplicate_groups = [rows for rows in image_hashes.values() if len(rows) > 1]
    conflicting_duplicate_groups = [
        rows for rows in duplicate_groups
        if len({label for _, label in rows}) > 1
    ]
    report["content_duplicates"] = {
        "duplicate_content_groups": len(duplicate_groups),
        "rows_in_duplicate_content_groups": sum(len(rows) for rows in duplicate_groups),
        "duplicate_groups_with_conflicting_labels": len(conflicting_duplicate_groups),
    }
    if inspect_near_duplicates:
        report["near_duplicate_screening"] = _near_duplicate_summary(
            perceptual_hashes,
            distance_threshold=near_duplicate_distance_threshold,
            max_comparisons=near_duplicate_max_comparisons,
            input_truncated=near_duplicate_images_skipped > 0,
        )
        report["near_duplicate_screening"]["images_skipped_after_limit"] = (
            near_duplicate_images_skipped
        )
        report["near_duplicate_screening"]["image_limit"] = near_duplicate_max_images
    else:
        report["near_duplicate_screening"] = {
            "enabled": False,
            "notice": "Near-duplicate screening was not requested.",
        }

    # Training readiness is deliberately stricter than a successful file audit.
    blockers: list[str] = []
    if frame.empty:
        blockers.append("manifest_has_no_rows")
    if report["class_count"] < 2:
        blockers.append("at_least_two_classes_required")
    if "patient_id" not in frame.columns:
        blockers.append("patient_id_column_missing")
        patient_support: dict[str, int] = {}
    else:
        patient_values = frame["patient_id"].fillna("").astype(str).str.strip()
        if patient_values.eq("").any():
            blockers.append("patient_id_values_missing")
        valid_patients = frame.loc[
            patient_values.ne("") & frame["label"].ne("")
        ].copy()
        patient_support = {
            str(label): int(
                valid_patients.loc[valid_patients["label"].eq(label), "patient_id"]
                .fillna("").astype(str).str.strip().nunique()
            )
            for label in sorted(valid_patients["label"].unique())
        }
        low_support = [
            label for label, count in patient_support.items() if count < 3
        ]
        if low_support:
            blockers.append("one_or_more_classes_have_fewer_than_three_patients")

    if frame["image_id"].eq("").any():
        blockers.append("image_id_values_missing")
    if frame["image_id"].duplicated().any():
        blockers.append("duplicate_image_ids")
    if frame["image_path"].eq("").any():
        blockers.append("image_paths_missing")
    if frame["label"].eq("").any():
        blockers.append("labels_missing")
    if (
        "lesion_id" in report
        and report["lesion_id"]["groups_with_multiple_labels"] > 0
    ):
        blockers.append("lesion_groups_have_conflicting_labels")
    if report["content_duplicates"]["duplicate_content_groups"]:
        blockers.append("duplicate_image_content_may_cause_data_leakage")
    if report["content_duplicates"]["duplicate_groups_with_conflicting_labels"]:
        blockers.append("duplicate_image_content_has_conflicting_labels")
    if inspect_near_duplicates and not report["near_duplicate_screening"]["scan_complete"]:
        blockers.append("near_duplicate_screening_incomplete")
    if inspect_near_duplicates and report["near_duplicate_screening"]["candidate_groups"]:
        blockers.append("near_duplicate_images_require_human_review")
    if not inspect_images:
        blockers.append("image_integrity_inspection_not_performed")
    else:
        integrity = report["file_integrity"]
        if integrity["missing_files"] or integrity["unsafe_paths_rejected"]:
            blockers.append("image_files_missing_or_unsafe")
        if integrity["decode_failures"]:
            blockers.append("image_decode_failures")
        if integrity["unsupported_formats"]:
            blockers.append("unsupported_image_formats")
        if integrity["zero_dimension_images"]:
            blockers.append("invalid_image_dimensions")

    report["training_readiness"] = {
        "ready_for_reviewer_signoff": len(blockers) == 0,
        "automatic_training_approval": False,
        "blocking_reasons": blockers,
        "distinct_patients_per_class": patient_support,
        "minimum_patients_per_class": 3,
        "notice": (
            "Passing this technical audit does not approve dataset licensing, privacy, "
            "clinical labels, representativeness, or use in a medical product. Human review "
            "and source-specific permission checks remain mandatory."
        ),
    }

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--image-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Skip image decoding and file-content hashing",
    )
    parser.add_argument(
        "--near-duplicate-screening",
        action="store_true",
        help="Enable bounded perceptual-hash screening; candidates require human review",
    )
    parser.add_argument(
        "--near-duplicate-max-images",
        type=int,
        default=2_000,
        help="Maximum images to hash for near-duplicate screening (default: 2000)",
    )
    parser.add_argument(
        "--near-duplicate-max-comparisons",
        type=int,
        default=1_000_000,
        help="Maximum pair comparisons (default: 1000000)",
    )
    parser.add_argument(
        "--near-duplicate-distance-threshold",
        type=int,
        default=6,
        help="64-bit difference-hash Hamming distance threshold (default: 6)",
    )
    args = parser.parse_args()

    report = audit_skin_manifest(
        args.manifest,
        args.image_root,
        inspect_images=not args.metadata_only,
        inspect_near_duplicates=args.near_duplicate_screening,
        near_duplicate_max_images=args.near_duplicate_max_images,
        near_duplicate_max_comparisons=args.near_duplicate_max_comparisons,
        near_duplicate_distance_threshold=args.near_duplicate_distance_threshold,
    )
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        print(f"Aggregate skin dataset audit written to {args.output}")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
