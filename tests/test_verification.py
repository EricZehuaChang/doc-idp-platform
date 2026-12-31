"""S4 acceptance tests use independently constructed inputs, not the replay oracle."""

import json
from decimal import Decimal

import pytest

from app.verification.ledger import Ledger
from app.verification.s4 import PriorOrders, reconcile


def bundle() -> dict[str, str]:
    fields = "trade_id,trade_date,known_at,buyer_id,vendor_id,sku,qty,unit,currency,tax,unit_price,amount,status\n"
    return {
        "policy.json": json.dumps(
            dict(
                version="test",
                history_days=180,
                min_history=5,
                D0=0.20,
                gamma=[0.4, 0.4, 0.2],
                min_M=0.8,
            )
        ),
        "customers.csv": "buyer_id,buyer,warehouse\nC,Buyer,East\n",
        "suppliers.csv": "vendor_id,vendor\nV,Seller\nV2,Other\n",
        "products.csv": "sku,product,unit\nA,Part,EA\nB,Other,EA\n",
        "contracts.csv": "contract_id,buyer_id,vendor_id,valid_from,valid_to,currency,tax\n"
        "K,C,V,2026-01-01,2026-06-30,CNY,gross\n",
        "contract_lines.csv": "contract_id,sku,unit\nK,A,EA\n",
        "history.csv": fields
        + "".join(
            f"H{i},2026-01-02,2026-01-03,C,V,A,1,EA,CNY,gross,{p}.00,{p}.00,confirmed\n"
            for i, p in enumerate([90, 95, 100, 105, 110])
        ),
    }


def po(**values: str) -> dict[str, str]:
    return {
        "order_id": "P-1",
        "buyer_id": "C",
        "vendor_id": "V",
        "contract_id": "K",
        "date": "2026-06-30",
        "due": "2026-06-30",
        "currency": "CNY",
        "tax": "gross",
        "lines[0].line": "01",
        "lines[0].sku": "A",
        "lines[0].unit": "EA",
        "lines[0].price": "115.00",
        "lines[0].qty": "2",
        "lines[0].amount": "230.00",
        "total": "230.00",
        **values,
    }


def test_price_deviation_preserves_candidate_and_traces_source():
    fields = po()
    result = reconcile(fields, Ledger.parse(bundle()))
    row = result.rows[0]
    assert (row.G, row.H, row.T, row.M) == (1, Decimal(".25"), 1, Decimal(".70"))
    assert row.history_n == 5 and row.baseline == 100
    assert result.flags == ["PRICE_DEVIATION"]
    assert fields == po()
    assert result.findings[0].path == "lines[0].price"
    assert result.header_M == row.M


def test_same_order_only_reference_changes():
    raw = bundle()
    raw["contract_lines.csv"] = raw["contract_lines.csv"].replace(",A,", ",B,")
    assert reconcile(po(), Ledger.parse(raw)).rows[0].G == 0
    raw = bundle()
    raw["history.csv"] = raw["history.csv"].replace("100.00", "101.00")
    assert reconcile(po(), Ledger.parse(raw)).rows[0].baseline == 101
    raw = bundle()
    raw["contracts.csv"] = raw["contracts.csv"].replace("06-30", "06-29")
    assert reconcile(po(), Ledger.parse(raw)).rows[0].T == 0


def test_history_is_as_of_order_and_like_for_like():
    raw = bundle()
    for i, (trade, known, unit, ccy, tax, state) in enumerate(
        [
            ("2026-01-01", "2026-01-01", "EA", "CNY", "gross", "confirmed"),  # 180 days
            ("2025-12-31", "2025-12-31", "EA", "CNY", "gross", "confirmed"),
            ("2026-06-30", "2026-06-30", "EA", "CNY", "gross", "confirmed"),
            ("2026-01-02", "2026-06-30", "EA", "CNY", "gross", "confirmed"),
            ("2026-01-02", "2026-01-02", "EA", "USD", "gross", "confirmed"),
            ("2026-01-02", "2026-01-02", "EA", "CNY", "net", "confirmed"),
            ("2026-01-02", "2026-01-02", "BOX", "CNY", "gross", "confirmed"),
            ("2026-01-02", "2026-01-02", "EA", "CNY", "gross", "void"),
        ]
    ):
        raw["history.csv"] += (
            f"X{i},{trade},{known},C,V,A,1,{unit},{ccy},{tax},999.00,999.00,{state}\n"
        )
    raw["history.csv"] += "P-1,2026-01-02,2026-01-02,C,V,A,1,EA,CNY,gross,999.00,999.00,confirmed\n"
    row = reconcile(po(), Ledger.parse(raw)).rows[0]
    assert row.history_n == 6 and row.baseline == Decimal("102.50")


def test_boundary_and_independent_time_anomaly():
    ledger = Ledger.parse(bundle())
    clean = po(**{"lines[0].price": "100.00"})
    edge = reconcile(po(**{"lines[0].price": "110.00"}), ledger)
    assert edge.header_M == Decimal(".8") and not edge.flags
    early = reconcile(clean, ledger, delivery={**clean, "date": "2026-06-29"})
    assert early.header_M == Decimal(".8") and early.flags == ["SHIP_BEFORE_PO"]
    assert not reconcile(clean, ledger).missing


def test_missing_and_conflicting_evidence_coexist():
    order = po(
        vendor_id="V2",
        **{
            "lines[1].line": "02",
            "lines[1].sku": "B",
            "lines[1].unit": "EA",
            "lines[1].price": "45",
        },
    )
    result = reconcile(order, Ledger.parse(bundle()))
    assert result.header_M is None and result.rows[0].M is not None
    assert result.rows[1].M is None and result.rows[1].G == 0
    assert result.missing == ["INSUFFICIENT_HISTORY"]
    assert sorted(result.flags) == ["PRICE_DEVIATION", "SKU_SCOPE", "SUPPLIER_EDGE"]


@pytest.mark.parametrize("key", ["date", "due", "contract_id", "lines[0].price", "lines[0].unit"])
def test_unavailable_dimension_cannot_pass(key):
    order = po()
    order.pop(key)
    result = reconcile(order, Ledger.parse(bundle()))
    assert result.header_M is None and result.missing


def test_duplicate_and_separator_collision_are_distinct():
    prior = PriorOrders()
    ledger = Ledger.parse(bundle())
    prior.add("P-1", "first")
    prior.add("P-1", "second")
    assert reconcile(po(), ledger, prior=prior).duplicate_of == "first"
    conflict = reconcile(po(order_id="P1"), ledger, prior=prior)
    assert conflict.duplicate_of is None and "AMBIGUOUS_PO" in conflict.missing
    assert reconcile(po(), ledger, prior=PriorOrders()).duplicate_of is None


def risk_policy():
    from app.verification.risk import RiskPolicy

    return RiskPolicy(
        weights_QOVM=[".2", ".3", ".2", ".3"],
        mu=".2",
        nu=".1",
        risk_edges=[".08", ".26"],
        C_cutoffs=[".75", ".9"],
        P_cutoffs=[".78", ".91"],
        amount_tier=20000,
        critical=["total", "price"],
        impact_coefficients=[1, "1.5"],
        critical_weight=3,
        other_weight=1,
        max_rechecks=1,
        anchor_total={"A": [0, 0, 20, 20]},
    )


def simulate_order(fields, spans=(), layout="A", **signals):
    from app.verification.risk import simulate

    doc = {"fields": fields, "boxes": {"total": [2, 2, 4, 4]}, "extra_spans": spans}
    return simulate(
        doc,
        layout,
        {"Q": ".98", "O_default": ".99", **signals},
        reconcile(fields, Ledger.parse(bundle())),
        risk_policy(),
    )


def clean_po():
    return po(**{"lines[0].price": "100", "lines[0].amount": "200", "total": "200"})


def test_challenge_binds_amount_and_position_and_deduplicates_error():
    old = {"label": "已作废金额", "text": "300", "bbox": [2, 2, 4, 4]}
    actual = {"label": "更正后订单合计", "text": "200", "bbox": [7, 7, 9, 9]}
    result = simulate_order({**clean_po(), "total": "300"}, [old, actual])
    assert result["flags"] == ["VOID_SELECTED"] and result["attempts"][0]["N"] == 1
    assert len(result["counterevidence"]) == 2 and result["final_route"] == "manual"
    assert (
        simulate_order(clean_po(), [{**actual, "label": "未作废金额", "bbox": [2, 2, 4, 4]}])[
            "final_route"
        ]
        == "auto"
    )
    assert simulate_order(clean_po(), [old, actual])["reverse_challenge"] is False
    assert simulate_order(clean_po(), layout="unseen")["final_route"] == "manual"


@pytest.mark.parametrize(
    ("retry", "expected"), [(".99", "auto"), (".60", "manual"), (None, "manual")]
)
def test_retry_uses_only_new_evidence(retry, expected):
    result = simulate_order(clean_po(), O_override={"total": ".55"}, retry_O_total=retry)
    assert result["initial_route"] == "recheck" and result["final_route"] == expected
    assert len(result["attempts"]) == (2 if retry else 1)


def test_strong_external_evidence_overrides_high_average_and_missing_ocr_stays_unknown():
    assert simulate_order(po())["initial_route"] == "manual"
    result = simulate_order(clean_po(), O_override={"total": None})
    assert result["attempts"][0]["R"] is None and result["final_route"] == "manual"


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("customers.csv", "buyer_id", "id"),
        ("contracts.csv", "2026-06-30", "2025-06-30"),
        ("contract_lines.csv", "K,A,EA", "K,unknown,EA"),
        ("contracts.csv", "K,C,V", "K,C,V9"),
        ("history.csv", "H0,", "H1,"),
        ("history.csv", "95.00", "95.001"),
        ("history.csv", "100.00", "NaN"),
        ("policy.json", '"D0": 0.2', '"D0": 0'),
        ("policy.json", "[0.4, 0.4, 0.2]", "[0.4, 0.4, 0.1]"),
    ],
)
def test_bad_snapshot_is_rejected_as_a_whole(name, old, new):
    files = bundle()
    files[name] = files[name].replace(old, new)
    with pytest.raises(ValueError):
        Ledger.parse(files)


def test_zero_baseline_cannot_produce_a_score():
    files = bundle()
    for price in [90, 95, 100, 105, 110]:
        files["history.csv"] = files["history.csv"].replace(f"{price}.00", "0.00")
    result = reconcile(po(), Ledger.parse(files))
    assert result.header_M is None and result.missing == ["ZERO_BASELINE"]


def test_cross_checks_join_on_line_number_and_reject_unrelated_orders():
    ledger = Ledger.parse(bundle())
    order = clean_po()
    order.update(
        {
            "lines[1]." + k: v
            for k, v in dict(line="02", sku="A", qty="7", price="95", unit="EA").items()
        }
    )
    swapped = {
        k.replace("lines[0]", "lines[x]")
        .replace("lines[1]", "lines[0]")
        .replace("lines[x]", "lines[1]"): v
        for k, v in order.items()
    }
    assert not reconcile(order, ledger, delivery=swapped, invoice=swapped).flags
    swapped.update({"lines[0].qty": "1", "lines[1].price": "70"})
    bad = reconcile(order, ledger, delivery=swapped, invoice=swapped)
    assert bad.flags == ["BILL_PRICE", "SHIP_QTY"]
    assert {f.source for f in bad.findings} == {"PO.lines[0].price", "PO.lines[1].qty"}
    unrelated = reconcile(
        order, ledger, invoice={**swapped, "order_id": "unrelated", "date": "1900-01-01"}
    )
    assert unrelated.missing == ["ORDER_LINK_UNKNOWN"] and not unrelated.flags


def test_studio_snapshot_is_tenant_bound_and_content_verified(tmp_path, monkeypatch):
    from app.tasks import s4_observation as observer
    from app.storage import LocalStorage

    storage = LocalStorage(tmp_path)
    monkeypatch.setattr(observer, "get_storage", lambda: storage)
    digest = observer.publish_snapshot("one", bundle())
    assert observer.publish_snapshot("one", bundle()) == digest
    assert observer.observe("other", digest, {}, 0)["missing"] == ["S4_UNAVAILABLE"]
    assert "LINES_MISSING" in observer.observe("one", digest, {}, 0)["missing"]
    next(tmp_path.rglob("*.json")).write_bytes(b"{}")
    assert observer.observe("one", digest, {}, 0)["missing"] == ["S4_UNAVAILABLE"]


def test_replay_uses_chronological_split_local_prior_with_no_answers(tmp_path):
    from scripts.replay_verification import predictions

    ref = tmp_path / "reference"
    ref.mkdir()
    for filename, body in bundle().items():
        folder = tmp_path if filename == "policy.json" else ref
        (folder / filename).write_text(body, encoding="utf-8-sig")
    tasks = []
    replays = []
    for key, split, time in [
        ("a", "dev", "10"),
        ("b", "dev", "09"),
        ("c", "test", "11"),
        ("d", "dev", "09"),
    ]:
        tasks.append(
            dict(
                case_id=key,
                split=split,
                received_at=f"2026-06-30T{time}:00:00+08:00",
                documents={"PO": {}},
            )
        )
        replays.append(dict(case_id=key, documents={"PO": {"fields": clean_po()}}))
    for filename, rows in [("tasks", tasks), ("replay", replays)]:
        (tmp_path / f"{filename}.jsonl").write_text(
            "\n".join(map(json.dumps, rows)), encoding="utf-8"
        )
    reports = list(predictions(tmp_path, "all"))
    assert [(r["case_id"], r["duplicate_of"]) for r in reports] == [
        ("b", None),
        ("d", None),
        ("a", "b"),
        ("c", None),
    ]


@pytest.mark.parametrize(
    ("q", "o", "route", "risk"),
    [
        ("0.75", "0.75", "manual", "medium"),
        ("0.92", "0.92", "recheck", "medium"),
        ("0.74", "0.74", "manual", "high"),
        ("0.93", "0.93", "auto", "low"),
    ],
)
def test_risk_edges_use_unrounded_values(q, o, route, risk):
    from app.verification.risk import simulate

    policy = risk_policy()
    policy.weights_QOVM = (Decimal("0.5"), Decimal("0.5"), Decimal(0), Decimal(0))
    fields = clean_po()
    result = simulate(
        {"fields": fields, "boxes": {"total": [2, 2, 4, 4]}},
        "A",
        {"Q": q, "O_default": o},
        reconcile(fields, Ledger.parse(bundle())),
        policy,
    )
    assert (result["initial_route"], result["attempts"][0]["risk"]) == (route, risk)
