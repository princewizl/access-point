"""
Onboard a business onto FIRS/NRS production (run on the Layer21 server).

    venv/bin/python scripts/onboard_business.py                          list the businesses
    venv/bin/python scripts/onboard_business.py --business KKON          check only, saves nothing
    venv/bin/python scripts/onboard_business.py --business KKON --apply  check, then save
    venv/bin/python scripts/onboard_business.py --new --apply            create a new business

It asks for the values on the business's NRS portal page (Enter keeps the current value),
checks them, tests the key and login against FIRS, shows what would change and, with
--apply, backs up the database and saves. No invoice is sent.

Options:
    --close-old-failures  mark failed invoices under the OLD business ID as "superseded" so
                          the retry job stops resending them; the sender resends the real ones
    --new-layer21-key     also issue a new Layer21 API key/secret (the sender must switch to it)
    --skip-firs-check     save without testing the credentials against FIRS
    --allow-test-mode     allow --apply while FIRS_TEST_MODE is on (staging only)
"""
import argparse
import getpass
import logging
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime
from types import SimpleNamespace

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)
logging.disable(logging.CRITICAL)

from app import app  # noqa: E402
import helpers  # noqa: E402
from models import db, Business, Invoices, InvoiceSubmission, User, generate_token  # noqa: E402

PRODUCTION_URL = "https://einvoice1.nrs.gov.ng"
SECRET_FIELDS = {"firs_api_secret", "nrs_password"}
LABELS = [
    ("name", "Business name"),
    ("tin", "TIN"),
    ("buisness_id", "NRS Business ID"),
    ("service_id", "Service ID, or paste the whole IRN template"),
    ("firs_api_key", "NRS API Key"),
    ("firs_api_secret", "NRS Client secret (hidden)"),
    ("firs_api_base", "NRS Base URL"),
    ("nrs_email", "NRS portal email"),
    ("nrs_password", "NRS portal password (hidden)"),
]


def ok(msg):
    print(f"  [ok]   {msg}")


def warn(msg):
    print(f"  [warn] {msg}")


def fail(msg):
    print(f"  [FAIL] {msg}")


def service_id_from(text):
    """Accept '4ED67188' or an IRN template such as '{{invoice_id}}-4ED67188-{{YYYYMMDD}}'."""
    text = re.sub(r"\{\{.*?\}\}", "", text).strip().strip("-").strip()
    return text.upper()


def ask_values(biz):
    print("\nEnter the values from the business's NRS portal page (Enter keeps the current value):")
    values = {}
    for field, label in LABELS:
        current = (getattr(biz, field, None) or "") if biz else ""
        if field == "firs_api_base" and not current:
            current = PRODUCTION_URL
        if field in SECRET_FIELDS:
            typed = getpass.getpass(f"  {label}{' [saved]' if current else ''}: ").strip()
            if typed:
                print(f"         {len(typed)} characters entered")
        else:
            typed = input(f"  {label}{f' [{current}]' if current else ''}: ").strip()
        values[field] = typed or current
    values["service_id"] = service_id_from(values["service_id"])
    values["firs_api_base"] = values["firs_api_base"].rstrip("/")
    values["buisness_id"] = values["buisness_id"].lower()
    return values


def check_values(v, biz):
    """Print problems; return True when nothing blocks saving."""
    good = True
    for field, label in LABELS:
        if not v[field]:
            if field in ("nrs_email", "nrs_password"):
                warn(f"{label}: empty - fine only if the sender puts its NRS login in every invoice")
            else:
                fail(f"{label} is required")
                good = False
    for field in ("buisness_id", "firs_api_key"):
        if v[field]:
            try:
                uuid.UUID(v[field])
            except ValueError:
                fail(f"{field}: not in the 8-4-4-4-12 format NRS uses")
                good = False
    if v["service_id"] and not re.fullmatch(r"[A-Z0-9]{8}", v["service_id"]):
        fail(f"Service ID must be 8 letters/digits, got {v['service_id']!r}")
        good = False
    elif v["service_id"] and v["buisness_id"].count("-") == 4 \
            and v["service_id"][4:].lower() != v["buisness_id"].split("-")[1]:
        warn("Service ID and Business ID don't follow the usual NRS pattern (last 4 of the Service ID = "
             "2nd group of the Business ID). Check both come from the same portal page.")
    if v["firs_api_base"] and not v["firs_api_base"].startswith("https://"):
        fail("NRS Base URL must start with https://")
        good = False
    elif v["firs_api_base"] and v["firs_api_base"] != PRODUCTION_URL:
        warn(f"Base URL is not the production one ({PRODUCTION_URL})")

    own_id = biz.id if biz else None
    for field, label in (("service_id", "Service ID"), ("buisness_id", "Business ID")):
        other = Business.query.filter(getattr(Business, field) == v[field], Business.id != own_id).first() if v[field] else None
        if other:
            fail(f"{label} is already used by business #{other.id} ({other.name})")
            good = False
    if good:
        ok("values look right")
    return good


def check_firs(v):
    """Call FIRS with the new credentials. Sends no invoice."""
    probe = SimpleNamespace(firs_api_key=v["firs_api_key"], firs_api_secret=v["firs_api_secret"],
                            firs_api_base=v["firs_api_base"])
    good = True
    with helpers.firs_business_context(probe):
        health = helpers.firs_self_health_check_call()
        if health.get("ok"):
            ok("FIRS self health check answered")
        else:
            warn(f"FIRS self health check: {str(health.get('error'))[:200]}")
        if v["nrs_email"] and v["nrs_password"]:
            try:
                helpers.firs_taxpayer_login(SimpleNamespace(
                    business_id=None, csid=v["nrs_email"], signature_value=v["nrs_password"]))
                ok("FIRS accepted the taxpayer login")
            except Exception as exc:
                fail(f"FIRS taxpayer login: {str(exc)[:300]}")
                good = False
        else:
            warn("no NRS login given, so the credentials were not fully tested")
            good = good and bool(health.get("ok"))
    return good


def old_links(biz):
    """Portal users, invoices and failed submissions tied to the business's current ID."""
    if not biz:
        return [], 0, []
    users = User.query.filter(User.business_id == biz.buisness_id).all()
    invoices = Invoices.query.filter(Invoices.business_id == biz.buisness_id).all()
    failures = []
    for inv in invoices:
        sub = (InvoiceSubmission.query.filter_by(invoice_id=inv.id)
               .order_by(InvoiceSubmission.id.desc()).first())
        if sub and sub.status and "fail" in sub.status:
            failures.append(sub)
    return users, len(invoices), failures


def backup():
    path = db.engine.url.database
    if db.engine.url.get_backend_name() != "sqlite" or not path or not os.path.exists(path):
        raise RuntimeError("cannot find the SQLite database to back up - nothing was saved")
    folder = os.path.join(os.path.expanduser("~"), "layer21-backups")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"before-onboarding-{datetime.now():%Y%m%d-%H%M%S}.db")
    src, dst = sqlite3.connect(path), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    os.chmod(target, 0o600)
    return target


def find_business(text):
    if text.isdigit():
        return db.session.get(Business, int(text))
    hits = Business.query.filter(Business.name.ilike(f"%{text}%")).all()
    if len(hits) > 1:
        print("More than one match - use the number:")
        for b in hits:
            print(f"  {b.id}  {b.name}")
        sys.exit(1)
    return hits[0] if hits else None


def list_businesses():
    print(f"{'#':<4} {'Name':<45} {'Service ID':<11} FIRS connection")
    for b in Business.query.order_by(Business.id).all():
        conn = (b.firs_api_base or "server URL") if helpers._own_firs_keys(b) else "server-wide keys"
        print(f"{b.id:<4} {(b.name or '')[:44]:<45} {b.service_id or '-':<11} {conn}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Onboard a business onto FIRS/NRS production")
    ap.add_argument("--business", help="number or part of the name of an existing business")
    ap.add_argument("--new", action="store_true", help="create a new business")
    ap.add_argument("--apply", action="store_true", help="save (default: check only)")
    ap.add_argument("--close-old-failures", action="store_true")
    ap.add_argument("--new-layer21-key", action="store_true")
    ap.add_argument("--skip-firs-check", action="store_true")
    ap.add_argument("--allow-test-mode", action="store_true")
    args = ap.parse_args(argv)

    with app.app_context():
        if not args.business and not args.new:
            list_businesses()
            return 0
        if args.business and args.new:
            ap.error("use --business or --new, not both")
        biz = None
        if args.business:
            biz = find_business(args.business)
            if not biz:
                print(f"No business matches {args.business!r}. Use --new to create one.")
                return 1
            print(f"Business #{biz.id}: {biz.name}")

        print("\n1. Server")
        if app.config.get("FIRS_TEST_MODE"):
            (warn if args.allow_test_mode else fail)(
                "FIRS_TEST_MODE is on: TIN lookup and transmit are SIMULATED. Production needs FIRS_TEST_MODE=False in .env")
            if not args.allow_test_mode:
                return 1
        else:
            ok("test mode is off")
        if app.config.get("FIRS_AUTO_SUBMIT"):
            warn("FIRS_AUTO_SUBMIT is on: invoices sent to /invoice/receive are validated and signed a "
                 "second time. Set FIRS_AUTO_SUBMIT=False in .env")

        values = ask_values(biz)
        print("\n2. Values")
        if not check_values(values, biz):
            return 1

        print("\n3. FIRS")
        if args.skip_firs_check:
            warn("skipped")
        elif not check_firs(values):
            print("\nFIRS did not accept the credentials. Nothing was saved.")
            return 1

        print("\n4. Changes")
        for field, label in LABELS:
            old = (getattr(biz, field, None) or "") if biz else ""
            if old != values[field]:
                if field in SECRET_FIELDS:
                    print(f"  {label.replace(' (hidden)', '')}: {'replaced' if old else 'set'}")
                else:
                    print(f"  {label.split(',')[0]}: {old or '(empty)'} -> {values[field]}")
        id_changes = bool(biz) and biz.buisness_id != values["buisness_id"]
        users, n_invoices, failures = old_links(biz) if id_changes else ([], 0, [])
        if id_changes:
            print(f"  {len(users)} portal users will move to the new Business ID")
            print(f"  {n_invoices} existing invoices stay under the old Business ID (admin only, not in the client portal)")
            if failures:
                print(f"  {len(failures)} of them failed: "
                      + ("will be marked superseded" if args.close_old_failures
                         else "the retry job will keep trying them - add --close-old-failures to stop that"))

        if not args.apply:
            print("\nCheck only - nothing was saved. Run again with --apply to save.")
            return 0
        if input("\nType YES to save: ").strip() != "YES":
            print("Cancelled - nothing was saved.")
            return 1

        print(f"\n5. Saving\n  backup: {backup()}")
        raw_secret = None
        try:
            if biz is None:
                biz = Business(is_active=True, tier="starter")
                db.session.add(biz)
            for field, _ in LABELS:
                setattr(biz, field, values[field] or None)
            if biz.id is None or args.new_layer21_key:
                import hashlib
                import hmac
                key = app.config.get("API_SECRET_KEY") or app.config.get("SECRET_KEY")
                if not key:
                    raise RuntimeError("API_SECRET_KEY is not configured on the server")
                raw_secret = generate_token(32)
                biz.api_key = generate_token(18)
                biz.api_secret_hmac = hmac.new(key.encode(), raw_secret.encode(), hashlib.sha256).hexdigest()
            for user in users:
                user.business_id = values["buisness_id"]
            if args.close_old_failures:
                for sub in failures:
                    sub.error = f"[superseded by production onboarding, was {sub.status}] {sub.error or ''}"
                    sub.status = "superseded"
            db.session.commit()
        except Exception:
            db.session.rollback()
            print("  Saving failed - nothing was changed.")
            raise
        ok(f"saved business #{biz.id}: {biz.name}")
        if raw_secret:
            print("\n  Layer21 credentials for the sender (shown once):")
            print(f"    API key:    {biz.api_key}\n    API secret: {raw_secret}")
        if id_changes or raw_secret:
            print(f"\n  The sender must use business_id {biz.buisness_id} in every invoice it posts to /invoice/receive.")
        print(f"  New IRNs will look like INV0001-{biz.service_id}-{datetime.now():%Y%m%d}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
