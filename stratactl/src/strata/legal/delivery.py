"""Official Module delivery notice.

Official Modules are licensed under the StrataBI Commercial License Agreement; Section 12
(Official Modules) of the Standard Order Terms v1.2, or a negotiated Order Form that
incorporates it, says which modules an order includes and for how long. Installing a module
is a delivery under those order documents, not the acceptance of separate terms.

Division of responsibility:
  * This client module SHOWS the operator which module, version and account a delivery is
    for and where the governing terms are, asks them to confirm the install (or takes
    --yes), and returns a small block saying how they confirmed.
  * StrataHQ's entitlement Lambda writes the AUTHORITATIVE delivery record, stamped with the
    SigV4-verified account and the maintenance tier HQ evaluates itself. A delivery made with
    the customer's license token is a delivery under the order documents whatever the client
    shows (Standard Order Terms 12.6), so a modified or automated client is still recorded.
"""

from __future__ import annotations

import datetime as dt
import os
import sys

from strata import __version__ as _CLI_VERSION
from strata.errors import StrataError

# Bump when the wording or the fields of the notice change.
NOTICE_VERSION = "2"
TERMS_REF = "Standard Order Terms v1.2, Section 12 (Official Modules)"
TERMS_URL = "https://shaleio.com/legal/StrataBI_Standard_Order_Terms_v1.2.html"

# The platform products are licensed by the order itself, not delivered as modules.
PLATFORM_IDS = frozenset({"stratabi", "stratabi_dev"})


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def notice_lines(*, module_id: str, version: str, account_id: str) -> list[str]:
    return [
        f"Installing module: {module_id}  v{version}  (account {account_id})",
        f"Delivered under your StrataBI order documents ({TERMS_REF}, or your Order Form)",
        "and licensed under the StrataBI Commercial License Agreement:",
        f"    {TERMS_URL}",
        "StrataHQ records this delivery against your AWS account.",
    ]


def confirm_delivery(*, module_id: str, version: str, account_id: str,
                     assume_yes: bool = False) -> dict:
    """Show the delivery notice and confirm the install. Returns the delivery_notice block
    for StrataHQ. Raises StrataError if the operator declines, or if no terminal is
    attached and nothing confirmed it.

    --yes, or STRATA_ASSUME_YES / STRATA_ACCEPT_ORDER_FORM (the older name, still honoured),
    confirm non-interactively."""
    shown_at = dt.datetime.now(dt.timezone.utc).isoformat()
    env_yes = _truthy(os.getenv("STRATA_ASSUME_YES", "")) or _truthy(os.getenv("STRATA_ACCEPT_ORDER_FORM", ""))

    print()
    for line in notice_lines(module_id=module_id, version=version, account_id=account_id):
        print(line)

    if assume_yes or env_yes:
        method = "cli:--yes" if assume_yes else "cli:env"
        print(f"Confirmed non-interactively ({method}).")
    else:
        if not sys.stdin.isatty():
            raise StrataError(
                "No interactive terminal is attached to confirm this install. Re-run with --yes "
                "(or set STRATA_ASSUME_YES=1) to proceed non-interactively."
            )
        reply = input(f"Proceed with {module_id}@{version}? [y/N] ").strip().lower()
        if reply not in ("y", "yes"):
            raise StrataError("Install not confirmed — nothing was extracted.")
        method = "cli:interactive"

    return {
        "confirmed": True,
        "notice_version": NOTICE_VERSION,
        "terms_url": TERMS_URL,
        "shown_at": shown_at,
        "confirmed_by": method,
        "cli_version": _CLI_VERSION,
    }


def fetch_notice(*, module_id: str, version: str, account_id: str) -> dict:
    """The notice for `fetch-bundle` / `entitlement resolve`: shown, not asked (those commands
    are non-interactive and the caller has already decided). Returns the block for StrataHQ,
    which records the delivery as made with the license token."""
    shown_at = dt.datetime.now(dt.timezone.utc).isoformat()
    for line in notice_lines(module_id=module_id, version=version, account_id=account_id):
        print(line.replace("Installing module:", "Fetching module:"), file=sys.stderr)
    return {
        "confirmed": False,
        "notice_version": NOTICE_VERSION,
        "terms_url": TERMS_URL,
        "shown_at": shown_at,
        "confirmed_by": "",
        "cli_version": _CLI_VERSION,
    }
