"""The monthly supplier email: subject, HTML letter, inline logos."""
from datetime import date

from tps.common import report_region, split_emails
from tps.config import ASSETS_DIR
from tps.db import email_failures, email_statuses
from tps.mailer import Attachment
from tps.metrics.summary import get_supplier_emails_map
from tps.metrics.supplier import get_supplier_countries_by_month
from tps.reports.html import _env

ENABLED_REGIONS: set[str] = {"BD"}  # add "CN" to switch China on

CONTACTS: dict[str, dict] = {
    "BD": {"countries": "Bangladesh, India, Sri Lanka, Pakistan, Turkey, Morocco",
           "name": "Rifath Jahan", "title": "Packaging Coordinator", "email": "RifathJahan@pac-d.com"},
    "CN": {"countries": "China, Myanmar, Cambodia, Vietnam, Indonesia",
           "name": "Claire Xian", "title": "Senior Packaging Service Coordinator", "email": "clairexian@pac-d.com"},
}

_LOGOS = [Attachment(f"{n}-logo.png", "image/png", (ASSETS_DIR / f"email-{n}-logo.png").read_bytes(), f"{n}-logo")
          for n in ("pacd", "primark")]


def email_subject(supplier: str, report_month: date) -> str:
    return ("Primark's Transit Packaging Optimization Program | TPS Compliance Monthly Report "
            f"(Initial Lines Only) | {supplier} | {report_month:%B %Y}")


def render_email(supplier: str, report_month: date) -> str:
    return _env.get_template("supplier_email.html.j2").render(
        supplier=supplier, month=f"{report_month:%B %Y}", contacts=CONTACTS)


def logo_attachments() -> list[Attachment]:
    return list(_LOGOS)


def plan_recipients(report_month: date, region: str) -> dict:
    """Who gets this month's mail in a region: to_send, skipped (no address), already_sent."""
    month = f"{report_month:%Y-%m}"
    emails_map = get_supplier_emails_map()
    done = email_statuses(report_month)
    failed = email_failures(report_month)
    plan = {"to_send": [], "skipped": [], "already_sent": []}
    for supplier, m, countries in get_supplier_countries_by_month():
        if m != month:
            continue
        if not countries:  # report_region would call it BD; list it once, there
            if region == "BD":
                plan["skipped"].append({"supplier": supplier, "reason": "No origin country in the data"})
            continue
        if report_region(countries) != f"{region}_Region":
            continue
        emails = split_emails(emails_map.get(supplier.strip().lower()))
        if supplier in done:
            plan["already_sent"].append({"supplier": supplier, "emails": emails,
                                         "status": done[supplier]["status"], "sent_at": done[supplier]["sent_at"]})
        elif emails:
            plan["to_send"].append({"supplier": supplier, "emails": emails, "last_error": failed.get(supplier)})
        else:
            plan["skipped"].append({"supplier": supplier, "reason": "No email address on the Suppliers page"})
    for lst in plan.values():
        lst.sort(key=lambda x: x["supplier"].lower())
    return plan
