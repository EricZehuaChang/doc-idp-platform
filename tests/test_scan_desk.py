import pytest
from fastapi import HTTPException

from scripts.scan_desk import Submission, check


def sample():
    return dict(
        case="c", reviewer="tester", ack=True, items=[dict(index=1, choice="keep", value="abc")]
    )


def test_requires_exact_lines_explicit_decisions_and_fresh_case():
    case = dict(case="c", lines=[dict(index=1, text="abc")])
    req = sample()
    assert check(case, Submission(**req))[0]["after"] == "abc"
    for invalid in (dict(case="d"), dict(items=[]), dict(items=req["items"] * 2), dict(ack=False)):
        with pytest.raises(HTTPException):
            check(case, Submission(**(req | invalid)))
    for bad in (dict(index=2), dict(choice="edit"), dict(value="xyz"), dict(choice="unknown")):
        with pytest.raises(HTTPException):
            check(case, Submission(**(req | dict(items=[req["items"][0] | bad]))))
    req["items"][0].update(choice="unknown", value="")
    assert check(case, Submission(**req))[0]["after"] is None


def test_isolated_desk_roundtrip(tmp_path):
    """Keep the desk's single-tenant settings and DB outside the main test process."""
    import subprocess
    import sys
    from pathlib import Path

    code = "from runpy import run_path;import sys;run_path(sys.argv[1])['roundtrip'](sys.argv[2])"
    subprocess.run(
        [sys.executable, "-c", code, str(Path(__file__).resolve()), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=45,
    )


def roundtrip(temp):
    import json
    from pathlib import Path
    from fastapi.testclient import TestClient
    from PIL import Image
    from app.verification.scan import digest
    from scripts.scan_desk import desk, read_case

    base = Path(temp)
    (base / "input").mkdir()
    image = base / "input" / "p.png"
    Image.new("RGB", (48, 48), "white").save(image)
    result = {
        "sha256": digest(image.read_bytes()),
        "first": [{"text": "abc", "bbox": [5, 5, 35, 35]}],
    }
    raw = json.dumps(dict(pages={"p.png": result})).encode()
    (base / "ocr.json").write_bytes(raw)
    plan = dict(
        ocr_sha256=digest(raw),
        page="p.png",
        credit="fixture",
        fields=[dict(index=0, label="test")],
        correction_only=True,
    )
    (base / "selection.json").write_text(json.dumps(plan))
    url = "http://127.0.0.1:8112"
    state = base / "state"
    with TestClient(desk(base, state, 8112), base_url=url) as c:
        page = c.get("/case").json()
        assert page["state"] == "open" and page["correction_only"] is True
        assert c.get("/image/0").headers["content-type"] == "image/png"
        assert c.get("/image/1").status_code == 404
        assert c.get("/case", headers={"host": "invalid"}).status_code == 403
        req = sample() | dict(case=page["case"], items=[dict(index=0, choice="edit", value="ab1")])
        assert c.post("/submit", json=req).status_code == 403
        c.headers["origin"] = url
        unchanged = req | dict(items=[dict(index=0, choice="keep", value="abc")])
        assert c.post("/submit", json=unchanged).status_code == 422
        assert not (state / "submission.json").exists()
        assert c.post("/submit", json=req).json() == {"state": "passed"}
        assert c.post("/submit", json=req).status_code == 409
        assert c.get("/case").json()["state"] == "passed"
    receipt = state / "receipt.json"
    logged = json.loads(receipt.read_bytes())
    assert logged["idp"]["revision"] == 1
    assert list(logged["idp"]["correction_ids"]) == ["line_0"]
    assert logged["idp"]["purpose"] == "test"
    receipt.unlink()  # simulate a crash between database commit and final receipt
    with TestClient(desk(base, state, 8112), base_url=url) as c:
        assert c.get("/case").json()["state"] == "passed"
        assert json.loads(receipt.read_bytes()) == logged
    image.write_bytes(b"changed")
    with pytest.raises(ValueError, match="source changed"):
        read_case(base)


def test_correction_only_needs_a_real_change():
    case = dict(case="c", correction_only=True, lines=[dict(index=1, text="abc")])
    for choice, value in [("keep", "abc"), ("unknown", ""), ("edit", "abc"), ("edit", "a bc")]:
        item = dict(index=1, choice=choice, value=value)
        with pytest.raises(HTTPException) as error:
            check(case, Submission(**(sample() | dict(items=[item]))))
        assert error.value.status_code == 422
    req = sample()
    req["items"][0].update(choice="edit", value="abd")
    assert check(case, Submission(**req))[0]["after"] == "abd"
