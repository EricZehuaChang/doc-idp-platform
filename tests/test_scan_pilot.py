import pytest
from PIL import Image, ImageDraw, ImageFilter

from app.verification.scan import quality, scan_page


def test_pixels_degrade_and_blank_is_unknown():
    crop = Image.new("L", (240, 48), "white")
    assert quality(crop)["Q"] is None
    for x in range(12, 210, 15):
        ImageDraw.Draw(crop).rectangle((x, 8, x + 4, 40), fill=12)
    assert quality(crop)["Q"] > quality(crop.filter(ImageFilter.GaussianBlur(2)))["Q"]


def test_bad_or_unrecognised_page_cannot_be_used():
    with pytest.raises(ValueError):
        scan_page(b"not png", "A")


def _pilot():
    from app.verification.scan_risk import ScanPolicy
    from app.verification.s4 import reconcile
    from app.verification.ledger import Ledger
    from tests.test_verification import bundle, po, risk_policy

    policy = ScanPolicy(
        **risk_policy().model_dump(),
        layouts={"x": "A"},
        studio_scan=dict(
            method="po-ocr-qovm-v1",
            engine_sha256="a" * 64,
            training_sha256="b" * 64,
            calibration_sha256="c" * 64,
            weights=[0.2, 0.3, 0.2, 0.3],
            char_floor=0.65,
        ),
    )
    s4 = reconcile(
        po(**{"lines[0].price": "100.00", "lines[0].amount": "200.00", "total": "200.00"}),
        Ledger.parse(bundle()),
    )
    values = {
        "total": "200.00",
        "lines[0].price": "100.00",
        "lines[0].amount": "200.00",
        "lines[0].qty": "2",
    }
    cells = {
        k: dict(value=v, O=1.0, Q=1.0, minimum=0.99, bbox=[4, 6, 16, 20], pixels="a")
        for k, v in values.items()
    }
    return (
        dict(engine=dict(sha256="a" * 64), input_sha256="d" * 64, layout="A", cells=cells),
        s4,
        policy,
    )


@pytest.mark.parametrize("feature", ["Q", "O", "minimum"])
def test_unsupported_signal_is_not_a_pass(feature):
    from app.verification.scan_risk import assess_scan

    scan, s4, policy = _pilot()
    scan["cells"]["total"][feature] = None
    result = assess_scan(scan, s4, policy, lambda _: scan)
    assert result["final_route"] == "manual"
    if feature != "minimum":
        assert result["attempts"][0]["P"] is None


def test_minimum_character_score_triggers_independent_reread():
    from app.verification.scan_risk import assess_scan

    scan, s4, policy = _pilot()
    assert assess_scan(scan, s4, policy, None)["final_route"] == "auto"
    scan["cells"]["total"]["minimum"] = 0

    def retry(names):
        assert names == ("total",)
        return {**scan, "cells": {"total": dict(scan["cells"]["total"], minimum=0.95, pixels="b")}}

    report = assess_scan(scan, s4, policy, retry)
    assert [x["route"] for x in report["attempts"]] == ["recheck", "auto"]
    for field, value, reason in (
        ("pixels", "a", "NO_NEW_EVIDENCE"),
        ("value", "201.00", "OCR_DISAGREEMENT"),
    ):
        evidence = retry(("total",))
        evidence["cells"]["total"][field] = value
        report = assess_scan(scan, s4, policy, lambda _: evidence)
        assert report["final_route"] == "manual" and reason in report["missing"] + report["flags"]


def test_quality_and_artifact_mismatch():
    from app.verification.scan_risk import assess_scan, ScanModel

    scan, s4, policy = _pilot()
    scan["cells"]["total"]["Q"] = 0.22
    report = assess_scan(scan, s4, policy, None)
    assert "POOR_IMAGE" in report["flags"] and report["final_route"] == "manual"
    scan["engine"]["sha256"] = "b" * 64
    with pytest.raises(ValueError):
        assess_scan(scan, s4, policy, None)
    with pytest.raises(ValueError):
        ScanModel.model_validate(
            {**policy.studio_scan.model_dump(), "weights": [0.1, 0.3, 0.2, 0.3]}
        )


def test_fit_recovers_predictive_input_and_retains_floor():
    import numpy as np
    from scripts.fit_scan_risk import fit

    x = np.array([[1, 0, 1, 1], [0, 1, 0, 1], [0, 0, 1, 0], [1, 1, 0, 0]], float)
    w = fit(x, x[:, 1], 0.0001, minimum=0.01)
    assert w[1] > 0.95 and min(w) >= 0.01 and abs(w.sum() - 1) < 1e-9
    with pytest.raises(ValueError):
        fit(x, np.zeros(4), 0)


def test_empty_and_zero_confidence_are_distinct(monkeypatch):
    from io import BytesIO
    from app.verification import scan

    def fake(images, return_word_box):
        assert return_word_box
        return [("Z", 0.0, [[0.0]])] + [("", 0.0, [[0.0]]) for _ in images[1:]], 0

    monkeypatch.setattr(scan, "_engine", lambda: (fake, {}))
    buf = BytesIO()
    Image.new("L", scan.SIZE, "white").save(buf, "PNG")
    cells = scan.scan_page(buf.getvalue(), "A")["cells"]
    assert cells["order_id"]["O"] == 0 and cells["order_id"]["minimum"] == 0
    assert cells["contract_id"]["O"] is None and cells["contract_id"]["char_scores"] == []


def test_template_cannot_opt_out_of_review():
    from pathlib import Path
    from app.tasks.scan_pilot import validate_template
    from app.skillengine.studio import package_from_yaml

    pkg = package_from_yaml(Path("configs/purchase_order_s4.yaml").read_text())
    validate_template(pkg)
    pkg.review_policy.mode = "never"
    with pytest.raises(ValueError):
        validate_template(pkg)


def test_pending_fields_include_s5_but_never_a_stale_revision():
    from types import SimpleNamespace
    from app.tasks.scan_pilot import review_targets

    obs = dict(
        mode="scan_pilot",
        result_revision=0,
        issues=[{"path": "lines[0].qty"}],
        s5=dict(flags=[], attempts=[{"weak": ["vendor_id", "buyer_id"], "failed": ["vendor_id"]}]),
    )
    file = SimpleNamespace(
        status="pending_verification", result_revision=0, document_meta={"s4": obs}
    )
    assert review_targets(file, ["Vendor"]) == ["Vendor", "Sold to Party", "Line Items"]
    file.result_revision = 1
    assert review_targets(file, []) == []
    file.result_revision = 0
    file.status = "passed"
    assert review_targets(file, ["Vendor"]) == []
