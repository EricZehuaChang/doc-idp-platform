"""Independently constructed native text, no dependency on the V1 generator."""

import json
from copy import deepcopy

import pytest

from app.parsers.base import Block, Page, UDR
from app.verification.ledger import Ledger
from app.verification.s4 import reconcile
from app.verification.studio import TextPolicy, assess
from tests.test_verification import bundle, po, risk_policy


def policy():
    return TextPolicy(
        **risk_policy().model_dump(), studio_text={"PO-A": "A"}, text_weights=[0.4, 0.2, 0.4]
    )


def check(
    total="200.00",
    *,
    extra=(),
    scale=1,
    marker="PO-A",
    x=5,
    price="100.00",
    line_text=None,
    **changes,
):
    fields = po(
        **{
            "lines[0].price": price,
            "lines[0].amount": str(int(float(price) * 2)) + ".00",
            "total": total,
            **changes,
        }
    )
    if not extra or extra[0][0].startswith("已作废"):
        line_text = "P-1 C V K 2026-06-30 CNY gross 01 A EA 2 " + price
    blocks = [
        Block(text="P-1 C V K 2026-06-30 CNY gross", bbox=[20, 60, 240, 68]),
        Block(text=line_text or "01 A EA 2 " + price + " 200.00", bbox=[50, 70, 250, 80]),
        Block(text=marker, bbox=[15, 90, 55, 99]),
        Block(text="订单合计", bbox=[0, 4, 3, 12]),
        Block(text="200.00", bbox=[x, 4, x + 8, 12]),
    ]
    for text, y in extra:
        blocks.append(Block(text=text, bbox=[1, y, 15, y + 5]))
    for b in blocks:
        b.bbox = [v * scale for v in b.bbox]
    udr = UDR(
        parser="pdfplumber",
        pages=[Page(page_no=1, width=595 * scale, height=842 * scale, blocks=blocks)],
    )
    before = deepcopy((fields, udr))
    s4 = reconcile(fields, Ledger.parse(bundle()))
    report = assess(fields, udr, s4, policy())
    assert (fields, udr) == before
    return json.loads(json.dumps(report, allow_nan=False))


def test_native_score_is_explicitly_separate_from_ocr():
    r = check()
    assert r["method"] == "native-text-v1" and r["final_route"] == "auto"
    assert r["attempts"][0]["P"] == 1 and r["attempts"][0]["R"] == 0
    assert "O" not in r["attempts"][0]["features"]["total"]
    assert check(scale=2)["anchor"] == "inside"
    assert check(x=45)["flags"] == ["ANCHOR_OUTLIER"]
    assert check(x=45)["final_route"] == "manual"


def test_void_and_corrected_are_separate_locations_not_double_penalized():
    r = check("300.00", extra=[("已作废金额 300.00", 14)])
    assert r["reverse_challenge"] and r["attempts"][0]["N"] == 1
    assert r["final_route"] == "manual" and len(r["locations"]) == 2
    assert r["locations"][0]["bbox"] != r["locations"][1]["bbox"]
    shifted = check("300.00", extra=[("已作废金额 300.00", 30)])
    assert shifted["attempts"][0]["N"] == 2
    assert shifted["flags"] == ["ANCHOR_OUTLIER", "VOID_SELECTED"]


def test_recheck_requires_new_label_and_location():
    r = check(extra=[("未作废金额 200.00", 30)])
    assert r["attempts"][-1]["source_blocks"] == [1]
    assert not r["reverse_challenge"]
    assert [a["route"] for a in r["attempts"]] == ["recheck", "auto"]
    assert r["attempts"][0]["features"]["total"]["C"] < r["attempts"][1]["features"]["total"]["C"]
    assert check(extra=[("订单合计 200.00", 30)])["final_route"] == "manual"
    assert check(extra=[("已作废金额 200.00", 30)])["final_route"] == "manual"


@pytest.mark.parametrize(
    "kw",
    [
        {"marker": "other"},
        {"total": "20.00"},
        {"lines[0].amount": ""},
        {"buyer_id": "Z"},
        {"lines[0].price": ""},
    ],
)
def test_unknown_and_malformed_cannot_pass(kw):
    r = check(**kw)
    assert r["missing"] and r["final_route"] == "manual" and r["attempts"][-1]["R"] is None


def test_invalid_policy():
    with pytest.raises(ValueError):
        TextPolicy(
            **risk_policy().model_dump(),
            studio_text={"PO-A": "unknown"},
            text_weights=[0.2, 0.1, 0.3],
        )


def test_reference_binding_and_prior_cutoff():
    from app.verification.register import Register, reconcile_register

    invoice = {
        "order_id": "P-1",
        "date": "2026-07-01",
        "lines[0].line": "01",
        "lines[0].sku": "A",
        "lines[0].unit": "EA",
        "lines[0].price": "99",
    }
    item = dict(
        order_id="P-1", sha256="a" * 64, partition="one", received_at="2026-06-30T13:00:00+08:00"
    )
    register = Register.validate_python(
        {
            "now": dict(item, invoice={"sha256": "b" * 64, "fields": invoice}),
            "tie": item,
            "future": dict(item, received_at="2026-06-30T13:00:01+08:00"),
            "other": dict(item, partition="two", received_at="2026-06-30T12:00:00+08:00"),
        }
    )
    ledger = Ledger.parse(bundle())
    report, links = reconcile_register(po(), ledger, register, "now", "a" * 64)
    assert links == {"invoice": "b" * 64} and report.flags == ["BILL_PRICE", "PRICE_DEVIATION"]
    assert "DUPLICATE_PO" in reconcile_register(po(), ledger, register, "future", "a" * 64)[0].flags
    for sid, digest in [("missing", "a" * 64), ("now", "0" * 64)]:
        r, links = reconcile_register(po(), ledger, register, sid, digest)
        assert not links and r.missing == ["LINK_UNVERIFIED"] and "BILL_PRICE" not in r.flags
    r, links = reconcile_register(po(order_id="wrong"), ledger, register, "now", "a" * 64)
    assert not links and "ORDER_LINK_UNKNOWN" in r.missing


def test_second_pass_cannot_reuse_unrelated_tokens_as_a_line():
    report = check(extra=[("未作废金额 200.00", 30)], line_text="无关段落 01 A EA 2 100.00")
    assert report["final_route"] == "manual" and "NO_NEW_EVIDENCE" in report["missing"]


def test_invalid_page_or_snapshot_cannot_offer_approval():
    from pydantic import ValidationError
    from app.verification.register import Register

    with pytest.raises(ValidationError):
        Register.validate_python(
            {
                "one": {
                    "received_at": "2026-06-01",
                    "order_id": "x",
                    "sha256": "abc",
                    "partition": "all",
                }
            }
        )
    r = assess(po(), UDR(parser="rapidocr"), reconcile(po(), Ledger.parse(bundle())), policy())
    assert (
        r["missing"] == ["NATIVE_PAGE_REQUIRED"]
        and not r["attempts"]
        and r["final_route"] == "manual"
    )


def test_risk_error_preserves_s4_and_foreign_snapshot_fails_closed(tmp_path, monkeypatch):
    from app.tasks import s4_observation as obs
    from app.storage import LocalStorage

    store = LocalStorage(tmp_path)
    monkeypatch.setattr(obs, "get_storage", lambda: store)
    files = bundle()
    files["policy.json"] = json.dumps(
        {**json.loads(files["policy.json"]), **policy().model_dump(mode="json")}
    )
    digest = obs.publish_snapshot("a", files)
    result = {"Total": {"$value": "200.00"}}

    def broken(*args):
        raise ValueError("not for logs")

    monkeypatch.setattr(obs, "assess", broken)
    report = obs.observe("a", digest, result, 0, UDR())
    assert "LINES_MISSING" in report["missing"]
    assert report["s5"]["missing"] == ["S5_UNAVAILABLE"]
    assert "not for logs" not in str(report)
    assert obs.observe("b", digest, result, 0, UDR())["missing"] == ["S4_UNAVAILABLE"]
