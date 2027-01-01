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


def test_authenticated_desk_uses_operator_on_both_events(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    code = (
        "from runpy import run_path;import sys;run_path(sys.argv[1])['authenticated'](sys.argv[2])"
    )
    subprocess.run(
        [sys.executable, "-c", code, str(Path(__file__).resolve()), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=45,
    )


def authenticated(temp):
    import json
    import re
    import secrets
    import sqlite3
    from pathlib import Path
    from fastapi.testclient import TestClient
    from PIL import Image
    from app.verification.scan import digest
    from scripts.scan_desk import desk

    folder = Path(temp)
    (folder / "input").mkdir()
    src = folder / "input/p.png"
    Image.new("RGB", (48, 48), "white").save(src)
    result = {"sha256": digest(src.read_bytes()), "first": [dict(text="abc", bbox=[4, 4, 34, 34])]}
    raw = json.dumps(dict(pages={"p.png": result})).encode()
    (folder / "ocr.json").write_bytes(raw)
    actor = "operator@example.com"
    plan = dict(
        ocr_sha256=digest(raw),
        page="p.png",
        credit="fixture",
        fields=[dict(index=0, label="test")],
        correction_only=True,
        login_email=actor,
    )
    (folder / "selection.json").write_text(json.dumps(plan))
    state = folder / "state"
    origin = "http://127.0.0.1:8123"
    pwd = secrets.token_urlsafe(18)
    req = dict(
        case=digest((folder / "selection.json").read_bytes()),
        ack=True,
        items=[dict(index=0, choice="edit", value="xy1")],
    )

    def connect():
        return TestClient(
            desk(folder, state, 8123),
            base_url=origin,
            headers={"origin": origin, "X-User": "untrusted"},
        )

    with connect() as c:
        assert c.get("/case").status_code == 401
        assert c.get("/image/0").status_code == 401
        assert c.get("/image/-1").status_code == 401
        assert c.post("/submit", json=req).status_code == 401
        link = state / "activate.html"
        token = re.search(r"#activate=([a-zA-Z0-9_-]+)", link.read_text())[1]
        assert token not in c.get("/").text and token not in c.get("/session").text
        assert c.post("/activate", json={"token": token, "password": pwd}).status_code == 200
        assert not link.exists()
        assert c.post("/activate", json={"token": token, "password": pwd}).status_code != 200
        assert c.get("/case").status_code == 401
        assert c.post("/login", json={"password": "wrong"}).status_code == 401
        bearer = c.post("/login", json={"password": pwd}).json()["access_token"]
        c.headers["Authorization"] = "Bearer " + bearer
        assert c.get("/case").json()["login_email"] == actor
        assert c.get("/image/0").status_code == 200
        assert c.post("/submit", json=req | dict(reviewer="other")).status_code == 422
        assert not (state / "submission.json").exists()
        assert c.post("/submit", json=req).json() == {"state": "passed"}
        assert c.post("/submit", json=req).status_code == 409
        for f in [state / "submission.json", state / "receipt.json"]:
            s = f.read_text()
            assert not any(word in s for word in [token, pwd, bearer, "untrusted"])
            assert json.loads(s)["reviewer"] == actor
    with sqlite3.connect(state / "test.db") as db:
        events = db.execute(
            "select action,actor from audit_log where action like 'review.%' order by created_at"
        ).fetchall()
        assert events == [("review.fields_patched", actor), ("review.passed", actor)]
        assert db.execute("select reviewer from corrections").fetchall() == [(actor,)]
        db.execute("update users set session_epoch=session_epoch+1")
    receipt = state / "receipt.json"
    saved = receipt.read_bytes()
    receipt.unlink()
    with connect() as c:
        assert not receipt.exists()
        c.headers["Authorization"] = "Bearer " + bearer
        assert c.get("/case").status_code == 401
        assert c.post("/resume", json={}).status_code == 401
        c.headers["Authorization"] = (
            "Bearer " + c.post("/login", json={"password": pwd}).json()["access_token"]
        )
        assert c.post("/resume", json={}).json() == {"state": "passed"}
        assert receipt.read_bytes() == saved
