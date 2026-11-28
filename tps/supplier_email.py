"""The monthly supplier email: subject, HTML letter, inline logos."""
from datetime import date

from tps.config import ASSETS_DIR
from tps.mailer import Attachment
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
