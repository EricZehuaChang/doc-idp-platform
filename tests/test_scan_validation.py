import pytest

from app.verification.scan_validation import compare, normalize, recognition


def test_scores_come_from_characters_without_defaulting_to_one():
    assert recognition(("Z", 0.0, [[0.0]]))["O"] == 0
    assert recognition(("", 0.0, [[0.0]]))["O"] is None
    with pytest.raises(ValueError):
        recognition(("A", 1.0, [[0.1]]))


def test_missing_region_requires_review_even_with_high_confidence():
    a = dict(bbox=[10, 10, 70, 24], text="样 本", Q=0.9, O=0.99, minimum=0.99)
    b = dict(a, bbox=[100, 100, 700, 240], text="样本")
    assert normalize("Ａ 1\n") == "A1"
    assert compare([a], [b], (100, 100), (1000, 1000))[0]["flags"] == []
    assert compare([a], [], (100, 100), (1000, 1000))[0]["flags"] == ["no_repeat"]
    assert compare([], [b], (100, 100), (1000, 1000))[0]["flags"] == ["repeat_only"]
    assert compare([a], [dict(b, text="样木")], (100, 100), (1000, 1000))[0]["flags"] == ["changed"]


def test_region_retry_uses_only_the_named_pixels_and_rejects_malformed_boxes():
    from PIL import Image
    from app.verification.scan_validation import read_regions

    class Reader:
        def text_rec(self, crops, return_word_box):
            assert return_word_box and len(crops) == 1
            assert crops[0].shape == (16, 32, 3)
            return [("12", 0.75, [[0.5, 1.0]])], 0

    roi = dict(scale=[100, 100], boxes={"part": [0, 0, 50, 25]})
    page = Image.new("RGB", (64, 64), "white")
    result = read_regions(Reader(), page, roi)["part"]
    assert result["bbox"] == [0, 0, 32, 16] and result["O"] == 0.75 and result["Q"] is None
    for rect in [[0, 0, 101, 12], [1, 1, 2, 3], [50, 50, 50, 50]]:
        with pytest.raises(ValueError):
            read_regions(Reader(), page, dict(roi, boxes={"part": rect}))


def test_strict_cents_do_not_fill_in_truncated_text_or_infer_an_answer():
    from app.verification.scan_validation import check_amounts

    a = {"net": "￥0.10", "tax": "¥0.20", "total": "0.30"}
    eq = {"net": 1, "tax": 1, "total": -1}
    assert check_amounts(a, eq)["outcome"] == "balanced"
    assert check_amounts(dict(a, tax="0.21"), eq)["difference_cents"] == 1
    for text in ("000", "0.2", "0.200", "O.20", "0.2 0", "0.20元", ""):
        assert check_amounts(dict(a, tax=text), eq)["outcome"] == "unreadable"
    assert check_amounts({}, eq)["outcome"] == "unreadable"
    with pytest.raises(ValueError):
        check_amounts(a, {})
