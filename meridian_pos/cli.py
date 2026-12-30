"""Unified CLI entry point for MeridianPOS."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import shlex
import signal
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable

from .core.backup import BackupError, BackupManager
from .core.config import StoreConfig, load_store_config
from .core.database import DatabaseManager
from .core.localization import COUNTRY_PROFILES, LocalizationService, format_money, get_country_profile
from .core.logging_audit import AuditLogger, configure_file_logging
from .core.security import DBAuthManager, Role, SecurityError, SessionToken, load_secret, read_secret_file
from .core.signing import generate_manifest_keypair, server_tls_context
from .peripherals.fiscal_manager import FiscalManager, z_report_as_dict
from .peripherals.hal import PaymentTerminal
from .peripherals.payment_driver import ManualPaymentTerminal, SimulatedPaymentTerminal
from .provisioning.engine import ProvisioningEngine, ProvisioningResult
from .provisioning.models import DeviceProfile
from .provisioning.os_commands import OsCommands, require_administrators_folder, require_root_folder
from .provisioning.touch import IDENTITY, apply_calibration
from .runtime.boot_sync import BootSynchronizer, sign_store_share
from .runtime.catalog import CatalogRepository
from .runtime.console import EXPECTED_ERRORS, RegisterConsole
from .runtime.cart import Cart
from .runtime.menu_import import read_menu, rupees
from .runtime.payments import TenderProcessor
from .runtime.register import format_inr
from .runtime.services import RegisterServices, build_services
from .runtime.waystation import WayStationServer
from .transfer.client import IDCSender, IDCTargetServer, build_idc_client, prune_sent
from .updates import UpdateManager, UpdatePoller, UpdateStatus, sign_updates

TOKEN_SECRET_ENV = "MERIDIAN_HMAC_SECRET"
MANIFEST_KEY_ENV = "MERIDIAN_MANIFEST_KEY"
MANIFEST_SIGNING_KEY_ENV = "MERIDIAN_MANIFEST_SIGNING_KEY"
MIN_PASSWORD_LENGTH = 8
DEMO_USER = "cashier1"
DEFAULT_DB = "data/meridian_pos.db"
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8080
SERVER_ARGS_NAME = "WAYSTATION_ARGS"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meridian-pos", description="MeridianPOS Store Terminal Platform")
    parser.add_argument("--config", default="config/store_default.ini", help="Path to store INI config")
    parser.add_argument("--db", help=f"Path to SQLite database, default {DEFAULT_DB}; sale-demo ignores it")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("register", help="Start the interactive cashier console")

    user_add = sub.add_parser("user-add", help="Create a user; the first user must be an admin")
    user_add.add_argument("--username", required=True)
    user_add.add_argument("--role", required=True, choices=[role.value for role in Role])
    user_add.add_argument("--admin", help="Admin who approves the change; required after the first user")

    user_disable = sub.add_parser("user-disable", help="Block a user from logging in")
    user_disable.add_argument("--username", required=True)
    user_disable.add_argument("--admin", required=True, help="Admin who approves the change")

    user_enable = sub.add_parser("user-enable", help="Re-enable a disabled user")
    user_enable.add_argument("--username", required=True)
    user_enable.add_argument("--admin", required=True, help="Admin who approves the change")

    user_reset = sub.add_parser("user-password-reset", help="Set a new password for an existing user")
    user_reset.add_argument("--username", required=True)
    user_reset.add_argument("--admin", required=True, help="Admin who approves the change")

    catalog = sub.add_parser("catalog-import", help="Create or change products from a JSON file")
    catalog.add_argument("--file", required=True, help="Catalog JSON, see config/catalog_sample.json")
    catalog.add_argument("--admin", required=True, help="Admin who approves the change")

    menu = sub.add_parser("menu-check", help="Check a menu CSV and write the catalog JSON for catalog-import")
    menu.add_argument("--file", required=True, help="Menu CSV, see config/menu_template.csv")
    menu.add_argument("--out", required=True, help="New catalog JSON; an existing file is not replaced")

    review = sub.add_parser("payment-review", help="List payments that could not be reversed, or resolve one")
    review.add_argument("--resolve", metavar="ID", help="Mark a payment as reversed after checking the terminal")
    review.add_argument("--admin", help="Admin who checked the payment; required with --resolve")

    sub.add_parser("backup", help="Write a verified database backup and delete audit events and delivered batches past retention")

    restore = sub.add_parser("restore", help="Replace the database with a backup; stop all services first")
    restore.add_argument("--from", dest="source", required=True, help="Backup file to restore")

    prov = sub.add_parser("provision", help="Run provisioning from a JSON device profile")
    prov.add_argument("--profile", required=True, help="Path to JSON profile")
    resume = sub.add_parser("provision-resume", help="Continue provisioning after a reboot or a failed step")
    for command in (prov, resume):
        command.add_argument("--work-dir", help="Folder for flags and trust status; default is next to the database")
        command.add_argument("--apply-os", action="store_true", help="Change this machine; needs Linux and root")

    touch = sub.add_parser("touch-calibrate", help="Set the touch calibration of this machine")
    touch.add_argument("--device", required=True, help="Touch device name, as listed by: xinput list --name-only")
    choice = touch.add_mutually_exclusive_group(required=True)
    choice.add_argument("--reset", action="store_true", help="Remove any correction, before a new calibration")
    choice.add_argument("--matrix", nargs=6, type=float, metavar="N", help="Matrix from the Touch screen of the web console")
    touch.add_argument("--apply-os", action="store_true", help="Change this machine; needs Linux and root")

    update_check = sub.add_parser("update-check", help="Verify and stage the signed updates of a folder now")
    update_check.add_argument("--source", help="Folder with manifest.json; default is source_dir from the config")

    update_sign = sub.add_parser("update-sign", help="Sign the packages listed in a folder's packages.json")
    update_sign.add_argument("--source", required=True)
    update_sign.add_argument("--version", required=True, type=int, help="Raise this number for each change")
    update_sign.add_argument("--signing-key", help="Ed25519 private signing key file (or set MERIDIAN_MANIFEST_SIGNING_KEY)")

    sub.add_parser("update-ledger", help="Print the update history as XML")

    keygen = sub.add_parser("manifest-keygen", help="Generate an Ed25519 keypair for signing and verifying manifests")
    keygen.add_argument("--out-dir", required=True, help="Folder for manifest.key (private) and manifest.pub (public)")

    sod = sub.add_parser("fiscal-sod", help="Run Fiscal Start-of-Day")
    sod.add_argument("--date", required=True, help="Business date (YYYY-MM-DD)")

    eod = sub.add_parser("fiscal-eod", help="Run Fiscal End-of-Day and emit Z-report")
    eod.add_argument("--date", required=True, help="Business date (YYYY-MM-DD)")
    eod.add_argument("--json", action="store_true", help="Print the Z-report as JSON instead of XML")

    flush = sub.add_parser("idc-flush", help="Send queued batches to the configured IDC target")
    flush.add_argument("--retry-rejected", action="store_true", help="Also send batches the receiver rejected before")

    receive = sub.add_parser("idc-receive", help="Receive the batches of the store's terminals and save them in the database")
    receive.add_argument("--host", default=SERVER_HOST, help=f"Address to listen on, default {SERVER_HOST}; others need TLS and keys")
    receive.add_argument("--port", type=int, help="Default is idc_target_port from the config")
    receive.add_argument("--tls-cert", help="TLS certificate file (PEM)")
    receive.add_argument("--tls-key", help="TLS private key file (PEM)")
    receive.add_argument(
        "--key", action="append", default=[], metavar="TERMINAL=FILE", help="IDC key of a terminal, such as IN00101-POS01=idc.key"
    )

    sub.add_parser("audit-verify", help="Check that no audit event was changed or removed from the middle")

    sync = sub.add_parser("store-sync", help="Apply the signed catalog and config from the Back Office share")
    sync.add_argument("--share", required=True, help="Mounted Back Office share")
    sync.add_argument("--runtime-dir", help="Folder for the received config files; default is next to the database")

    share_sign = sub.add_parser("store-share-sign", help="Sign a Back Office share after changing it")
    share_sign.add_argument("--share", required=True, help="Share that contains STORE_CONFIG")
    share_sign.add_argument("--version", required=True, type=int, help="Raise this number for each change")
    share_sign.add_argument("--signing-key", help="Ed25519 private signing key file (or set MERIDIAN_MANIFEST_SIGNING_KEY)")

    sub.add_parser("recover", help="Check the database and finish or remove work that a crash interrupted")

    ws = sub.add_parser("waystation", help="Start the web console and monitoring server")
    _add_server_options(ws)
    ws.add_argument("--env-file", help=f"Read the options above from {SERVER_ARGS_NAME} in this file instead")

    demo = sub.add_parser("sale-demo", help="Run a synthetic QSR cash sale from login to shift close")
    demo.add_argument("--date", default="2026-12-27", help="Business date (YYYY-MM-DD)")
    demo.add_argument("--scratch-db", help="Keep the demo in this database, never a store's own; default is a temporary one")

    setup = sub.add_parser("store-setup", help="Select country and configure country-specific store fields")
    setup.add_argument("--country", help=f"Country code ({', '.join(sorted(COUNTRY_PROFILES))})")
    setup.add_argument("--field", action="append", default=[], metavar="KEY=VALUE", help="Country field value")
    setup.add_argument("--admin", help="Admin who approves the change (required when users exist)")

    return parser


def _add_server_options(parser: argparse.ArgumentParser) -> None:
    """Add the options of the web server. One that is not given is None, see _server_options."""
    parser.add_argument("--host", help=f"Address to listen on, default {SERVER_HOST}; other machines need TLS")
    parser.add_argument("--port", type=int, help=f"Default {SERVER_PORT}")
    parser.add_argument("--tls-cert", help="TLS certificate file (PEM)")
    parser.add_argument("--tls-key", help="TLS private key file (PEM)")


def _server_options(args: argparse.Namespace) -> argparse.Namespace:
    """Return host, port, tls_cert and tls_key from the command line, or from the file given with --env-file.

    Raises ValueError if both are used or the file has no usable setting, and FileNotFoundError without the file.
    A wrong option in the file ends the program with a usage message, as on the command line.
    """
    if args.env_file:
        if any(value is not None for value in (args.host, args.port, args.tls_cert, args.tls_key)):
            raise ValueError("--env-file replaces the other options. Use one or the other.")
        parser = argparse.ArgumentParser(prog=args.env_file, add_help=False, allow_abbrev=False)
        _add_server_options(parser)
        args = parser.parse_args(_read_server_args(Path(args.env_file)))
    args.host = args.host or SERVER_HOST
    args.port = SERVER_PORT if args.port is None else args.port
    return args


def _read_server_args(path: Path) -> list[str]:
    """Split the value of WAYSTATION_ARGS in an environment file as systemd writes it. The last line that sets it wins."""
    value = None
    for line in path.read_text(encoding="utf-8-sig").splitlines():  # PowerShell 5.1 and Notepad write a mark.
        name, separator, text = line.strip().partition("=")
        if separator and name.strip() == SERVER_ARGS_NAME:
            value = text.strip()
    if value is None:
        raise ValueError(f"{path} does not set {SERVER_ARGS_NAME}.")
    if value.count('"') == 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    words = shlex.shlex(value, posix=True, punctuation_chars=False)
    words.whitespace_split = True
    words.commenters = ""
    words.escape = ""  # A backslash is part of a Windows path.
    try:
        return list(words)
    except ValueError as exc:
        raise ValueError(f"{SERVER_ARGS_NAME} in {path} has a quotation mark without a partner.") from exc


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "sale-demo":  # It must never touch the store's books, and the installed launcher always gives --db.
        with tempfile.TemporaryDirectory(prefix="meridian-demo-") as folder:
            args.db = args.scratch_db or str(Path(folder) / "demo.db")
            return _run(args)
    args.db = args.db or DEFAULT_DB
    return _run(args)


def _run(args: argparse.Namespace) -> int:
    """Run one parsed command and print an expected failure as a single line."""
    try:
        if args.command == "menu-check":  # Needs no store, login or database.
            return _menu_check(args)
        config = load_store_config(args.config)
        if args.command == "restore":  # Runs without opening the possibly damaged database.
            return _restore(args)
        log_dir = Path(config.log_dir)
        if getattr(args, "apply_os", False):
            _check_elevated_folders(args)
            log_dir = _data_dir(args) / "logs"  # log_dir belongs to the service user.
        db = DatabaseManager(args.db)
        try:
            audit = AuditLogger(db)
            configure_file_logging(log_dir)
            return COMMANDS[args.command](args, config, db, audit)
        finally:
            db.close()
    except (*EXPECTED_ERRORS, BackupError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _data_dir(args: argparse.Namespace) -> Path:
    """Return the folder that holds the database and all other state."""
    return Path(args.db).parent


def _windows_provisioning_dir() -> Path:
    return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "MeridianPOS" / "provisioning"


def _check_elevated_folders(args: argparse.Namespace) -> None:
    """Before root or an administrator opens any file, check that no other user can change the folders.

    The web server could otherwise put a link or a forged run there. Raises PermissionError.
    """
    OsCommands.for_this_machine(apply=True)  # Reports missing rights first.
    folders = [_data_dir(args)]
    if getattr(args, "work_dir", None):
        folders.append(Path(args.work_dir))
    if sys.platform == "win32":
        allowed = _windows_provisioning_dir().absolute().resolve()
        for folder in folders:
            if not folder.absolute().resolve().is_relative_to(allowed):
                raise PermissionError(
                    f"Provisioning state cannot be kept in {folder}: other users can use folders outside {allowed}."
                )
        for folder in folders:
            require_administrators_folder(folder)
        return
    for folder in folders:
        require_root_folder(folder)


def _token_secret(args: argparse.Namespace) -> bytes:
    return load_secret(TOKEN_SECRET_ENV, _data_dir(args) / "hmac.key", create=True)


def _restore(args: argparse.Namespace) -> int:
    safety_copy = BackupManager.restore(Path(args.source), Path(args.db))
    print(f"Restored {args.db} from {args.source}")
    if safety_copy:
        print(f"Previous database kept as {safety_copy}")
    return 0


def _backup(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    path = BackupManager(db, audit, Path(config.backup_dir), config.backup_keep).create()
    print(f"Backup written to {path}")
    print(f"Audit events removed: {audit.prune(config.log_history_days)}")
    print(f"Delivered sync batches removed: {prune_sent(db, config.log_history_days)}")
    return 0


def _register(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    # The audit log still goes to the log file and database; on screen it would break up the session.
    for handler in logging.getLogger("meridian_pos").handlers:
        if type(handler) is logging.StreamHandler:
            handler.setLevel(logging.CRITICAL)
    services = _start_services(args, config, db, audit)
    sender = IDCSender(build_idc_client(config, db, audit), audit)
    sender.start()
    try:
        RegisterConsole(services, read_password=lambda prompt: getpass.getpass(prompt)).cmdloop()
    finally:
        sender.stop()
    return 0


def _start_services(
    args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger
) -> RegisterServices:
    """Check the database, finish or remove work that a crash interrupted, and build the services."""
    problems = db.integrity_errors()
    if problems:
        raise RuntimeError(f"Database integrity check failed: {problems[0]}. Restore a backup.")
    services = build_services(db, config, _token_secret(args), _payment_terminal(args, config))
    removed = services.sales.recover_incomplete_sales()
    finished, _ = services.returns.finish_pending_returns()
    if finished:
        print(f"Finished {finished} interrupted return(s).")
    if removed:
        print(f"Removed {removed} unfinished sale(s) from an earlier crash.")
    money = _money_format(config, db)
    for row in TenderProcessor(db, services.payment_terminal, audit).unresolved():
        print(f"Warning: {row['tender_type']} reversal of {money(row['amount_paise'])} is open. Run payment-review.")
    return services


def _recover(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    _start_services(args, config, db, audit)
    print("Database check passed.")
    return 0


def _payment_terminal(args: argparse.Namespace, config: StoreConfig) -> PaymentTerminal:
    if config.payment_mode == "manual":
        return ManualPaymentTerminal()
    return SimulatedPaymentTerminal(state_path=_data_dir(args) / "simulated_payments.json")


def _approve_as_admin(auth: DBAuthManager, username: str) -> SessionToken:
    token = auth.authenticate(username, getpass.getpass(f"Password for {username}: "))
    auth.verify_token(token, required_roles=[Role.ADMIN])
    return token


def _read_new_password(username: str) -> str:
    password = getpass.getpass(f"New password for {username}: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"The password must have at least {MIN_PASSWORD_LENGTH} characters.")
    if getpass.getpass("Repeat new password: ") != password:
        raise ValueError("The passwords do not match.")
    return password


def _user_add(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    auth = DBAuthManager(db)
    if auth.has_admin():
        if not args.admin:
            raise SecurityError("Adding a user needs --admin <username>.")
        actor = _approve_as_admin(auth, args.admin).username
    elif args.role != Role.ADMIN.value:
        raise SecurityError("The first user must be an admin.")
    else:
        actor = args.username
    if auth.user_exists(args.username):
        raise ValueError(f"User {args.username} already exists.")
    password = _read_new_password(args.username)
    auth.register_user(args.username, password, Role(args.role))
    audit.record(actor, "user_added", f"user={args.username} role={args.role}")
    print(f"User {args.username} added as {args.role}.")
    return 0


def _user_disable(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    if args.username == args.admin:
        raise ValueError("An admin cannot disable their own account.")
    auth = DBAuthManager(db)
    _approve_as_admin(auth, args.admin)
    auth.deactivate_user(args.username)
    audit.record(args.admin, "user_disabled", f"user={args.username}")
    print(f"User {args.username} disabled.")
    return 0


def _user_enable(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    auth = DBAuthManager(db)
    _approve_as_admin(auth, args.admin)
    auth.enable_user(args.username)
    audit.record(args.admin, "user_enabled", f"user={args.username}")
    print(f"User {args.username} enabled.")
    return 0


def _user_password_reset(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    auth = DBAuthManager(db)
    _approve_as_admin(auth, args.admin)
    password = _read_new_password(args.username)
    auth.reset_password(args.username, password)
    audit.record(args.admin, "user_password_reset", f"user={args.username}")
    print(f"Password reset for {args.username}.")
    return 0


def _catalog_import(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    _approve_as_admin(DBAuthManager(db), args.admin)
    count = CatalogRepository(db).import_catalog(data)
    audit.record(args.admin, "catalog_import", f"products={count}")
    print(f"Imported {count} product(s).")
    return 0


def _menu_check(args: argparse.Namespace) -> int:
    menu = read_menu(Path(args.file))
    with open(args.out, "x", encoding="utf-8") as file:
        file.write(json.dumps(menu.catalog, indent=2, ensure_ascii=False) + "\n")
    print(f"{'Code':<20} {'Name':<24} {'Menu price':>10} {'GST':<8} {'Stored':>9} {'Rate':>6} {'Customer pays':>13}")
    for item in menu.items:
        kind = "included" if item.includes_gst else "without"
        rate = f"{item.gst_rate_bps / 100:g}%"
        print(
            f"{item.sku:<20} {item.name[:24]:<24} {rupees(item.menu_paise):>10} {kind:<8} "
            f"{rupees(item.stored_paise):>9} {rate:>6} {rupees(item.customer_paise):>13}"
        )
    if menu.differences:
        print("\nPrices that include GST and are not charged exactly (rupees):")
        for line in menu.differences:
            print(f"  {line}")
    print(f"\nWrote {args.out} with {len(menu.items)} item(s). Compare the table with your menu before catalog-import.")
    return 0


def _money_format(config: StoreConfig, db: DatabaseManager) -> Callable[[int], str]:
    """Return a function that writes an amount in the store's currency."""
    store = LocalizationService(db, config.resolved_country, config.default_country_fields).current()
    return lambda amount: format_money(amount, store.profile.currency_code)


def _payment_review(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    payments = TenderProcessor(db, _payment_terminal(args, config), audit)
    if args.resolve:
        if not args.admin:
            raise SecurityError("Resolving a payment needs --admin <username>.")
        payments.resolve(args.resolve, _approve_as_admin(DBAuthManager(db), args.admin).username)
        print("Payment marked as reversed.")
        return 0
    rows = payments.unresolved()
    money = _money_format(config, db)
    for row in rows:
        print(f"{row['id']}  {row['tender_type']}  {money(row['amount_paise'])}  {row['approval_code']}  {row['created_at']}")
    print(f"{len(rows)} payment(s) to check.")
    return 0


def _provision(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    profile = DeviceProfile.from_json_file(args.profile)
    return _print_provisioning(_provisioning_engine(args, db, audit).execute(profile))


def _provision_resume(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    result = _provisioning_engine(args, db, audit).resume()
    if result is None:
        print("No unfinished provisioning run.")
        return 0
    return _print_provisioning(result)


def _touch_calibrate(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    summary = apply_calibration(
        OsCommands.for_this_machine(args.apply_os), args.device, IDENTITY if args.reset else args.matrix
    )
    if args.apply_os:
        audit.record("provisioning", "touch_calibration_applied", summary)
    print(summary)
    return 0


def _provisioning_engine(args: argparse.Namespace, db: DatabaseManager, audit: AuditLogger) -> ProvisioningEngine:
    work_dir = Path(args.work_dir) if args.work_dir else _data_dir(args) / "provisioning"
    return ProvisioningEngine(db, audit, work_dir, OsCommands.for_this_machine(args.apply_os))


def _print_provisioning(result: ProvisioningResult) -> int:
    print(json.dumps(result.__dict__, indent=2))
    return 0 if result.status == "completed" else 1


def _update_manager(config: StoreConfig, db: DatabaseManager, audit: AuditLogger, verify: bool = True) -> UpdateManager:
    key = _manifest_key(config) if verify else None
    return UpdateManager(db, audit, config, Path(config.update_staging_dir), key)


def _update_check(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    source = args.source or config.update_source_dir
    if not source:
        raise ValueError("Use --source, or set source_dir in the config.")
    results = _update_manager(config, db, audit).check(Path(source))
    for package_id, status in results.items():
        print(f"{package_id}: {status.value}")
    return 1 if {UpdateStatus.FAILED, UpdateStatus.BAD_CHECKSUM} & set(results.values()) else 0


def _update_sign(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    count = sign_updates(Path(args.source), args.version, _manifest_signing_key(args, config))
    print(f"Signed {count} package(s) as version {args.version}.")
    return 0


def _update_ledger(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    print(_update_manager(config, db, audit, verify=False).export_xml_ledger())
    return 0


def _fiscal_sod(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    FiscalManager(db, audit, config, _data_dir(args) / "fiscal").start_of_day(args.date)
    print(f"SOD completed for {args.date}")
    return 0


def _fiscal_eod(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    report = FiscalManager(db, audit, config, _data_dir(args) / "fiscal").end_of_day(args.date)
    print(json.dumps(z_report_as_dict(report), indent=2) if args.json else report)
    return 0


def _idc_flush(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    client = build_idc_client(config, db, audit)
    if args.retry_rejected:
        client.retry_rejected()
    sent, failed = client.flush_pending()
    print(f"IDC flush: sent={sent} failed={failed}")
    return 1 if failed else 0


def _idc_receive(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    if bool(args.tls_cert) != bool(args.tls_key):
        raise ValueError("Use --tls-cert and --tls-key together.")
    keys = {}
    for entry in args.key:
        terminal_id, separator, file = entry.partition("=")
        if not separator or not terminal_id or not file:
            raise ValueError(f"Invalid --key '{entry}'; expected TERMINAL=FILE.")
        keys[terminal_id] = read_secret_file(Path(file))
    tls = server_tls_context(args.tls_cert, args.tls_key) if args.tls_cert else None
    port = config.idc_target_port if args.port is None else args.port
    server = IDCTargetServer(args.host, port, keys or None, tls, db)
    stop = _stop_on_signal()
    server.start()
    print(f"Receiving batches on {args.host}:{server.port}{' with TLS' if tls else ''} (Ctrl+C to stop)", flush=True)
    stop.wait()
    server.stop()
    return 0


def _stop_on_signal() -> threading.Event:
    """Return an event that Ctrl+C or a service stop sets."""
    stop = threading.Event()
    for signal_number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signal_number, lambda *_: stop.set())
    return stop


def _audit_verify(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    checked, wrong = audit.verify_chain()
    if wrong is not None:
        print(f"Audit event {wrong} was changed, or an event before it was removed. {checked} event(s) before it are intact.")
        return 1
    print(f"Audit log intact: {checked} event(s) checked.")
    return 0


def _manifest_key(config: StoreConfig) -> bytes:
    return load_secret(MANIFEST_KEY_ENV, Path(config.manifest_key_file))


def _manifest_signing_key(args: argparse.Namespace, config: StoreConfig) -> bytes:
    if getattr(args, "signing_key", None):
        return load_secret(MANIFEST_SIGNING_KEY_ENV, Path(args.signing_key))
    if os.getenv(MANIFEST_SIGNING_KEY_ENV):
        return load_secret(MANIFEST_SIGNING_KEY_ENV, Path(config.manifest_key_file))
    return _manifest_key(config)


def _manifest_keygen(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    priv_path, pub_path = out_dir / "manifest.key", out_dir / "manifest.pub"
    if priv_path.exists() or pub_path.exists():
        raise ValueError(f"Manifest keys already exist in {out_dir}.")
    priv, pub = generate_manifest_keypair()
    fd = os.open(priv_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(priv + b"\n")
    pub_path.write_bytes(pub + b"\n")
    print(f"Wrote {priv_path} (keep secret) and {pub_path} (deploy to terminals).")
    return 0


def _store_sync(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    runtime_dir = Path(args.runtime_dir) if args.runtime_dir else _data_dir(args) / "runtime"
    logs = sorted(Path(config.log_dir).glob("*.log"))
    sync = BootSynchronizer(config, audit, db, _manifest_key(config))
    result = sync.run(Path(args.share), runtime_dir, logs)
    print(f"Store sync: files={result.configs_synced} diagnostics={result.diagnostics_uploaded}")
    return 0


def _store_share_sign(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    count = sign_store_share(Path(args.share), args.version, _manifest_signing_key(args, config))
    print(f"Signed {count} file(s) as version {args.version}.")
    return 0


def _waystation(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    options = _server_options(args)
    if bool(options.tls_cert) != bool(options.tls_key):
        raise ValueError("Use --tls-cert and --tls-key together.")
    tls = server_tls_context(options.tls_cert, options.tls_key) if options.tls_cert else None
    services = _start_services(args, config, db, audit)
    server = WayStationServer(services, FiscalManager(db, audit, config, _data_dir(args) / "fiscal"), options.host, options.port, tls)
    workers: list[IDCSender | UpdatePoller] = [IDCSender(build_idc_client(config, db, audit), audit)]
    if config.update_source_dir:
        manager = _update_manager(config, db, audit)
        workers.append(
            UpdatePoller(manager, Path(config.update_source_dir), config.poll_timeout_sec, config.poll_jitter_sec)
        )
    stop = _stop_on_signal()
    server.start()
    for worker in workers:
        worker.start()
    print(f"WayStation listening on {'https' if tls else 'http'}://{options.host}:{server.port} (Ctrl+C to stop)", flush=True)
    stop.wait()
    server.stop()
    for worker in workers:
        worker.stop()
    return 0


def _sale_demo(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    services = build_services(db, config, _token_secret(args))
    if services.auth.has_users(other_than=DEMO_USER):
        raise ValueError("sale-demo writes a demo user, prices, and a sale. Give --scratch-db a new file, not a store database.")
    services.auth.register_user(DEMO_USER, "synth-demo-pass", Role.CASHIER)
    try:
        return _run_sale_demo(args, services)
    finally:
        services.auth.deactivate_user(DEMO_USER)  # Its password is public.


def _run_sale_demo(args: argparse.Namespace, services: RegisterServices) -> int:
    token = services.auth.authenticate(DEMO_USER, "synth-demo-pass")
    services.catalog.seed_sample_qsr_catalog()
    shift = services.shifts.open_shift(token, args.date, opening_float_paise=50000)

    cart = Cart()
    cart.add_item(services.catalog.get_product("QSR-BGR-01"), 2)
    cart.add_item(services.catalog.get_product("QSR-BEV-01"), 1)
    receipt = services.sales.complete_cash_sale(
        token, shift, cart, tendered_paise=50000, idempotency_key=f"demo-{args.date}-1"
    )
    print(receipt.receipt_text)

    report = services.shifts.close_shift(token)
    print(f"Shift Closed: {report.shift.shift_id}")
    print(f"Day Total ({report.day_sale_count} sale): {format_inr(report.day_total_paise)}")
    return 0


def _store_setup(args: argparse.Namespace, config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> int:
    auth = DBAuthManager(db)
    actor = "setup"
    if auth.has_users():
        if not args.admin:
            raise SecurityError("Changing store country settings needs --admin <username>.")
        actor = _approve_as_admin(auth, args.admin).username
    service = LocalizationService(db, config.resolved_country, config.default_country_fields)
    current = service.current()
    country_code = args.country
    if not country_code:
        print("Supported countries:")
        for code, prof in COUNTRY_PROFILES.items():
            print(f"  {code}: {prof.name} ({prof.currency_code}, {prof.tax_name})")
        country_code = input(f"Country code [{current.country_code}]: ").strip() or current.country_code
    profile = get_country_profile(country_code)
    values: dict[str, str] = {}
    for item in args.field:
        if "=" not in item:
            raise ValueError(f"Invalid --field '{item}'; expected KEY=VALUE.")
        key, value = item.split("=", 1)
        values[key.strip()] = value.strip()
    if not args.field and sys.stdin.isatty():
        print(f"\nFields for {profile.name} ({profile.currency_code}, {profile.tax_name}):")
        for spec in profile.fields:
            req = "required" if spec.required else "optional"
            hint = f" e.g. {spec.placeholder}" if spec.placeholder else ""
            hint += "".join(f"; {value or 'empty'} = {label}" for value, label in spec.choices)
            existing = current.fields.get(spec.key, "") if current.country_code == profile.code else ""
            default_hint = f" [{existing}]" if existing else ""
            entered = input(f"  {spec.label} ({req}{hint}){default_hint}: ").strip()
            if entered or existing:
                values[spec.key] = entered or existing
    saved = service.configure(profile.code, values)
    audit.record(actor, "store_localization", f"country={saved.country_code}")
    print(f"Configured {saved.profile.name} ({saved.profile.currency_code}, {saved.profile.tax_name}).")
    return 0


COMMANDS = {
    "register": _register,
    "user-add": _user_add,
    "user-disable": _user_disable,
    "user-enable": _user_enable,
    "user-password-reset": _user_password_reset,
    "catalog-import": _catalog_import,
    "payment-review": _payment_review,
    "backup": _backup,
    "provision": _provision,
    "provision-resume": _provision_resume,
    "touch-calibrate": _touch_calibrate,
    "update-check": _update_check,
    "update-sign": _update_sign,
    "update-ledger": _update_ledger,
    "manifest-keygen": _manifest_keygen,
    "fiscal-sod": _fiscal_sod,
    "fiscal-eod": _fiscal_eod,
    "idc-flush": _idc_flush,
    "idc-receive": _idc_receive,
    "audit-verify": _audit_verify,
    "store-sync": _store_sync,
    "store-share-sign": _store_share_sign,
    "recover": _recover,
    "waystation": _waystation,
    "sale-demo": _sale_demo,
    "store-setup": _store_setup,
}


if __name__ == "__main__":
    sys.exit(main())
