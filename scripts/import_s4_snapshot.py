"""Install a validated PO snapshot for an isolated Studio tenant. Does not enable it."""

import argparse
from pathlib import Path

from app.tasks.s4_observation import publish_snapshot
from app.verification.ledger import read_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory containing policy.json and reference/")
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    print(publish_snapshot(args.tenant, read_bundle(args.inputs)))


if __name__ == "__main__":
    main()
