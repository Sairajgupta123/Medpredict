"""Tests for privacy-conscious skin-image manifest audit."""

import json

import pandas as pd
from PIL import Image

from ml.datasets.audit_skin_manifest import audit_skin_manifest


def test_audit_checks_images_groups_and_duplicate_content(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    Image.new("RGB", (16, 16), color="red").save(image_root / "one.jpg")
    Image.new("RGB", (16, 16), color="red").save(image_root / "duplicate.jpg")
    Image.new("RGB", (0 + 16, 16), color="blue").save(image_root / "two.png")

    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2", "i3"],
            "image_path": ["one.jpg", "duplicate.jpg", "two.png"],
            "label": ["A", "A", "B"],
            "patient_id": ["p1", "p1", "p2"],
            "lesion_id": ["l1", "l1", "l2"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)
    assert report["row_count"] == 3
    assert report["patient_id"]["unique_groups"] == 2
    assert report["lesion_id"]["unique_groups"] == 2
    assert report["content_duplicates"]["duplicate_content_groups"] == 1
    assert report["file_integrity"]["missing_files"] == 0
    assert report["file_integrity"]["decode_failures"] == 0
    assert report["training_readiness"]["ready_for_reviewer_signoff"] is False
    assert "duplicate_image_content_may_cause_data_leakage" in report[
        "training_readiness"
    ]["blocking_reasons"]
    rendered = json.dumps(report)
    assert "p1" not in rendered
    assert "one.jpg" not in rendered



def test_audit_blocks_conflicting_labels_within_same_lesion(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    Image.new("RGB", (32, 32), color="red").save(image_root / "one.png")
    Image.new("RGB", (32, 32), color="blue").save(image_root / "two.png")
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2"],
            "image_path": ["one.png", "two.png"],
            "label": ["label_a", "label_b"],
            "patient_id": ["patient-1", "patient-1"],
            "lesion_id": ["lesion-x", "lesion-x"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)

    assert report["lesion_id"]["groups_with_multiple_labels"] == 1
    assert "lesion_groups_have_conflicting_labels" in report[
        "training_readiness"
    ]["blocking_reasons"]
    rendered = json.dumps(report)
    assert "lesion-x" not in rendered
    assert "patient-1" not in rendered



def test_audit_scopes_reused_lesion_ids_to_each_patient(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    Image.new("RGB", (32, 32), color="red").save(image_root / "one.png")
    Image.new("RGB", (32, 32), color="blue").save(image_root / "two.png")
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2"],
            "image_path": ["one.png", "two.png"],
            "label": ["label_a", "label_b"],
            "patient_id": ["patient-1", "patient-2"],
            # Local lesion IDs can legitimately repeat for different patients.
            "lesion_id": ["lesion-1", "lesion-1"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)

    assert report["lesion_id"]["unique_groups"] == 2
    assert report["lesion_id"]["groups_with_multiple_labels"] == 0
    assert "lesion_groups_have_conflicting_labels" not in report[
        "training_readiness"
    ]["blocking_reasons"]



def test_near_duplicate_screening_flags_similar_images_for_review(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    base = Image.new("RGB", (128, 128), color="white")
    for x in range(20, 100):
        for y in range(20, 100):
            base.putpixel((x, y), (20, 80, 160))
    base.save(image_root / "one.png")
    # Re-encoding the same visual content should remain a near-duplicate candidate.
    base.save(image_root / "two.jpg", quality=92)
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2"],
            "image_path": ["one.png", "two.jpg"],
            "label": ["A", "A"],
            "patient_id": ["p1", "p2"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(
        manifest, image_root, inspect_near_duplicates=True
    )

    screening = report["near_duplicate_screening"]
    assert screening["scan_complete"] is True
    assert screening["candidate_pairs"] >= 1
    assert screening["candidate_groups"] == 1
    assert "near_duplicate_images_require_human_review" in report[
        "training_readiness"
    ]["blocking_reasons"]
    rendered = json.dumps(report)
    assert "p1" not in rendered
    assert "one.png" not in rendered


def test_near_duplicate_screening_is_bounded_and_blocks_incomplete_scan(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    rows = []
    for index in range(4):
        filename = f"image-{index}.png"
        Image.new("RGB", (64, 64), color=(index * 40, 80, 120)).save(
            image_root / filename
        )
        rows.append(
            {
                "image_id": f"i{index}",
                "image_path": filename,
                "label": "A" if index < 2 else "B",
                "patient_id": f"p{index}",
            }
        )
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(rows).to_csv(manifest, index=False)

    report = audit_skin_manifest(
        manifest,
        image_root,
        inspect_near_duplicates=True,
        near_duplicate_max_comparisons=2,
    )

    assert report["near_duplicate_screening"]["scan_complete"] is False
    assert report["near_duplicate_screening"]["pair_comparisons"] == 2
    assert "near_duplicate_screening_incomplete" in report[
        "training_readiness"
    ]["blocking_reasons"]


def test_near_duplicate_screening_rejects_invalid_limits(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1"],
            "image_path": ["missing.png"],
            "label": ["A"],
        }
    ).to_csv(manifest, index=False)

    import pytest

    with pytest.raises(ValueError, match="distance_threshold"):
        audit_skin_manifest(
            manifest,
            image_root,
            near_duplicate_distance_threshold=65,
        )
    with pytest.raises(ValueError, match="near_duplicate_max_comparisons"):
        audit_skin_manifest(
            manifest,
            image_root,
            near_duplicate_max_comparisons=0,
        )



def test_near_duplicate_screening_image_limit_marks_scan_incomplete(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    rows = []
    for index in range(3):
        filename = f"image-{index}.png"
        Image.new("RGB", (64, 64), color=(index * 50, 80, 120)).save(
            image_root / filename
        )
        rows.append(
            {
                "image_id": f"i{index}",
                "image_path": filename,
                "label": "A" if index < 2 else "B",
                "patient_id": f"p{index}",
            }
        )
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(rows).to_csv(manifest, index=False)

    report = audit_skin_manifest(
        manifest,
        image_root,
        inspect_near_duplicates=True,
        near_duplicate_max_images=2,
    )

    screening = report["near_duplicate_screening"]
    assert screening["images_hashed"] == 2
    assert screening["images_skipped_after_limit"] == 1
    assert screening["scan_complete"] is False
    assert "near_duplicate_screening_incomplete" in report[
        "training_readiness"
    ]["blocking_reasons"]


def test_near_duplicate_screening_requires_image_inspection(tmp_path) -> None:
    import pytest

    image_root = tmp_path / "images"
    image_root.mkdir()
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1"],
            "image_path": ["one.png"],
            "label": ["A"],
        }
    ).to_csv(manifest, index=False)

    with pytest.raises(ValueError, match="requires image inspection"):
        audit_skin_manifest(
            manifest,
            image_root,
            inspect_images=False,
            inspect_near_duplicates=True,
        )


def test_audit_rejects_path_traversal_and_reports_missing_file(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2"],
            "image_path": ["../../outside.jpg", "missing.jpg"],
            "label": ["A", "B"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)
    assert report["file_integrity"]["unsafe_paths_rejected"] == 1
    assert report["file_integrity"]["missing_files"] == 1


def test_audit_rejects_symlink_to_file_outside_image_root(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    outside = tmp_path / "outside.png"
    Image.new("RGB", (32, 32), color="red").save(outside)
    (image_root / "linked.png").symlink_to(outside)
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["image-1"],
            "image_path": ["linked.png"],
            "label": ["A"],
            "patient_id": ["patient-1"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)

    assert report["file_integrity"]["unsafe_paths_rejected"] == 1
    assert report["file_integrity"]["missing_files"] == 0
    assert "image_files_missing_or_unsafe" in report["training_readiness"]["blocking_reasons"]


def test_audit_requires_manifest_columns(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    manifest = tmp_path / "bad.csv"
    pd.DataFrame({"path": ["a.jpg"], "target": ["A"]}).to_csv(
        manifest, index=False
    )

    import pytest

    with pytest.raises(ValueError, match="missing required columns"):
        audit_skin_manifest(manifest, image_root)


def test_metadata_only_skips_content_duplicate_check(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1"],
            "image_path": ["not-downloaded.jpg"],
            "label": ["A"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root, inspect_images=False)
    assert report["file_integrity"]["inspection_performed"] is False
    assert report["content_duplicates"]["duplicate_content_groups"] == 0


def test_audit_marks_dataset_ready_only_after_technical_gates(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    rows = []
    for label in ("A", "B"):
        for patient_index in range(3):
            filename = f"{label}_{patient_index}.png"
            Image.new(
                "RGB",
                (256, 256),
                color=(patient_index * 20 + (0 if label == "A" else 100), 80, 120),
            ).save(image_root / filename)
            rows.append(
                {
                    "image_id": f"image-{label}-{patient_index}",
                    "image_path": filename,
                    "label": label,
                    "patient_id": f"patient-{label}-{patient_index}",
                }
            )

    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(rows).to_csv(manifest, index=False)
    report = audit_skin_manifest(manifest, image_root)

    assert report["training_readiness"]["ready_for_reviewer_signoff"] is True
    assert report["training_readiness"]["automatic_training_approval"] is False
    assert report["training_readiness"]["distinct_patients_per_class"] == {
        "A": 3,
        "B": 3,
    }
    rendered = json.dumps(report)
    assert "patient-A-0" not in rendered
    assert "A_0.png" not in rendered


def test_audit_blocks_training_readiness_without_patient_groups(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    Image.new("RGB", (256, 256), color="purple").save(image_root / "one.png")
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1"],
            "image_path": ["one.png"],
            "label": ["A"],
        }
    ).to_csv(manifest, index=False)

    report = audit_skin_manifest(manifest, image_root)
    assert report["training_readiness"]["ready_for_reviewer_signoff"] is False
    assert "patient_id_column_missing" in report["training_readiness"]["blocking_reasons"]



def test_audit_blocks_empty_manifest_and_single_class_dataset(tmp_path) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()

    empty_manifest = tmp_path / "empty.csv"
    pd.DataFrame(columns=["image_id", "image_path", "label", "patient_id"]).to_csv(
        empty_manifest, index=False
    )
    empty_report = audit_skin_manifest(empty_manifest, image_root)
    assert "manifest_has_no_rows" in empty_report["training_readiness"]["blocking_reasons"]
    assert "at_least_two_classes_required" in empty_report["training_readiness"]["blocking_reasons"]

    Image.new("RGB", (32, 32), color="orange").save(image_root / "only.png")
    single_class_manifest = tmp_path / "single.csv"
    pd.DataFrame(
        {
            "image_id": ["i1", "i2", "i3"],
            "image_path": ["only.png", "only.png", "only.png"],
            "label": ["A", "A", "A"],
            "patient_id": ["p1", "p2", "p3"],
        }
    ).to_csv(single_class_manifest, index=False)
    single_report = audit_skin_manifest(single_class_manifest, image_root)
    assert "at_least_two_classes_required" in single_report["training_readiness"]["blocking_reasons"]


def test_audit_hashes_images_without_reading_entire_file_into_memory(tmp_path, monkeypatch) -> None:
    image_root = tmp_path / "images"
    image_root.mkdir()
    Image.new("RGB", (16, 16), color="teal").save(image_root / "one.png")
    manifest = tmp_path / "manifest.csv"
    pd.DataFrame(
        {
            "image_id": ["i1"],
            "image_path": ["one.png"],
            "label": ["A"],
            "patient_id": ["p1"],
        }
    ).to_csv(manifest, index=False)

    def reject_read_bytes(_self):
        raise AssertionError("Image hashing must use bounded-memory streaming reads")

    monkeypatch.setattr("pathlib.Path.read_bytes", reject_read_bytes)
    report = audit_skin_manifest(manifest, image_root)
    assert report["file_integrity"]["decode_failures"] == 0
    assert report["content_duplicates"]["duplicate_content_groups"] == 0
