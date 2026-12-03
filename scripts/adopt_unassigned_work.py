#!/usr/bin/env python3
"""Attest and adopt one unassigned owner's existing work into an organization.

Dry-run first; apply requires the reviewed inventory digest and writer fence.
Database credentials are read from a named environment variable and never printed.
"""

import argparse
import json
import os
import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
_backend = _root / "src/backend" if (_root / "src/backend/app").is_dir() else _root
sys.path.insert(0, str(_backend))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-url-env",
        required=True,
        help="Name of an existing environment variable containing the target URL",
    )
    parser.add_argument("--user", required=True, help="User email or UUID")
    parser.add_argument("--organization", required=True, help="Organization name or UUID")
    parser.add_argument("--actor", required=True, help="Platform administrator email or UUID")
    parser.add_argument("--reason", required=True, help="Attested reason for the correction")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Persist the adoption")
    mode.add_argument("--dry-run", action="store_true", help="Rehearse and roll back (default)")
    parser.add_argument("--expected-digest")
    parser.add_argument(
        "--writers-fenced",
        action="store_true",
        help="Attest API, workers and external operations are fenced",
    )
    args = parser.parse_args()
    target = os.environ.get(args.database_url_env)
    if not target:
        parser.error("Target environment variable is unset or empty")
    try:
        # Set before importing models/configuration; no implicit application target.
        os.environ["TROSHKA_DATABASE__URL"] = target
        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url
        from sqlalchemy.orm import Session

        from app.models import QuotaReadiness  # noqa: F401 -- register all tables
        from app.schemas.quota import AccountingUnavailable
        from app.services.unassigned_adoption import adopt

        if args.apply and make_url(target).get_backend_name() != "postgresql":
            parser.error("Apply requires PostgreSQL")
        engine = create_engine(target, hide_parameters=True)
        try:
            with Session(engine) as db:
                result = adopt(
                    db,
                    user_ref=args.user,
                    organization_ref=args.organization,
                    actor_ref=args.actor,
                    reason=args.reason,
                    expected_digest=args.expected_digest,
                    apply=args.apply,
                    writers_fenced=args.writers_fenced,
                )
            print(json.dumps(result, sort_keys=True))
        finally:
            engine.dispose()
    except AccountingUnavailable as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 1
    except Exception:
        # SQLAlchemy exceptions and URLs may contain credentials/full row values.
        print(
            "Adoption failed; transaction rolled back. Recheck the target, conflicts, "
            "in-flight work and the reviewed inventory digest.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
