"""Install a validated PO snapshot for an isolated Studio tenant. Does not enable it."""

import argparse
import json
from pathlib import Path

from app.tasks.s4_observation import publish_snapshot
from app.verification.ledger import read_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory containing policy.json and reference/")
    parser.add_argument("--tenant", required=True)
    parser.add_argument(
        "--native-v1",
        action="store_true",
        help="opt in to native-text observation for synthetic V1 POs only",
    )
    parser.add_argument(
        "--register", type=Path, help="server-prepared sample and source register JSON"
    )
    args = parser.parse_args()
    files = read_bundle(args.inputs)
    if args.native_v1:
        files = native_bundle(files)
    if args.register:
        files = with_register(files, json.loads(args.register.read_text(encoding="utf-8")))
    print(publish_snapshot(args.tenant, files))


def with_register(files: dict[str, str], register: dict) -> dict[str, str]:
    policy = json.loads(files["policy.json"])
    policy["studio_register"] = register
    return {**files, "policy.json": json.dumps(policy, sort_keys=True)}


def native_bundle(files: dict[str, str]) -> dict[str, str]:
    policy = json.loads(files["policy.json"])
    policy.update(
        studio_text={f"IDP / SYNTHETIC DATA PO-{layout} 01 / 01": layout for layout in ("A", "B")},
        text_weights=[0.4, 0.2, 0.4],
    )
    return {**files, "policy.json": json.dumps(policy, sort_keys=True)}


if __name__ == "__main__":
    main()
