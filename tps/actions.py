"""The pipeline's user-facing operations, free of any UI.

The web app runs these as background jobs. Long operations report through
progress(done, total, message); every operation returns a Result.
"""

import logging
import queue
import re
import shutil
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from openpyxl import Workbook

from tps import config, mailer
from tps.common import get_report_month, report_region, safe_filename, split_emails
from tps.db import clear_raw_data, email_statuses, log_email, set_supplier_emails
from tps.extract import extract_by_supplier, extract_monthly, monthly_path, supplier_workbook
from tps.jobs import Cancelled
from tps.ingest import import_supplier_emails, is_file_processed, process_file
from tps.metrics.summary import get_latest_data_month, get_summary_sources, get_supplier_emails_map
from tps.metrics.supplier import get_supplier_countries_by_month, get_supplier_kpis, get_suppliers_for_month
from tps.reports.kpi_report import render_kpi_report
from tps.reports.pdf import close_browser, html_to_pdf
from tps.reports.summary_excel import render_summary_excel
from tps.reports.supplier_report import render_report
from tps.supplier_email import (ENABLED_REGIONS, email_subject, logo_attachments, plan_recipients,
                                render_email)

logger = logging.getLogger(__name__)

# ponytail: render threads, each driving its own headless Chromium (~200 MB).
# Chromium does the heavy lifting in its own processes, so threads parallelise fine;
# raise on a machine with more cores and memory, lower if it struggles.
PDF_WORKERS = config.PDF_WORKERS


@dataclass
class Result:
    summary: str
    files: list[Path] = field(default_factory=list)
    folder: Path | None = None
    details: list[str] = field(default_factory=list)


MAX_REQUEST_BYTES = 4_000_000  # Graph's sendMail request limit, JSON incl. base64 attachments
SEND_PAUSE = 2.5  # seconds between sends
_pause = time.sleep  # test seam


def _no_progress(done: int, total: int, message: str) -> None:
    pass


def summary_path(report_month: date) -> Path:
    return config.month_folder(report_month) / f"Summary_Report_{report_month:%B_%Y}.xlsx"


def kpi_path(report_month: date) -> Path:
    return config.month_folder(report_month) / f"KPI_Report_{report_month:%B_%Y}.pdf"


def latest_data_month() -> date:
    """Most recent month with handover data; the config default when the DB is empty."""
    return get_latest_data_month() or get_report_month()


def month_status(report_month: date) -> dict:
    """What exists for a month: data in the DB, and which outputs are on disk."""
    folder = config.month_folder(report_month)

    def stamp(paths, **extra):
        paths = list(paths)
        if not paths:
            return None
        newest = max(p.stat().st_mtime for p in paths)
        return {"count": len(paths), "updated": datetime.fromtimestamp(newest, timezone.utc).isoformat(), **extra}

    reports = folder / config.SUPPLIER_REPORTS
    data = folder / config.SUPPLIER_DATA
    summary, kpi = summary_path(report_month), kpi_path(report_month)
    combined = monthly_path(report_month.year, report_month.month)
    return {
        **get_summary_sources(report_month),
        "outputs": {
            "supplier-reports": stamp(reports.glob("*/*.pdf"), folder=reports),
            "summary": stamp([summary] if summary.exists() else [], file=summary),
            "kpi": stamp([kpi] if kpi.exists() else [], file=kpi),
            "extract": stamp(data.glob("*/*.xlsx"), folder=data),
            "all-supplier-data": stamp([combined] if combined.exists() else [], file=combined),
        },
    }


def load_transaction_files(paths, reprocess: bool = False, progress=_no_progress) -> Result:
    """Load bi-weekly exports into raw_data. Files already loaded are skipped
    unless reprocess is set; loading a file again replaces its rows."""
    loaded, details = 0, []
    for i, path in enumerate(paths):
        name = Path(path).name
        progress(i, len(paths), f"Loading {name}")
        logger.info(f"Processing file: {path}")
        if not reprocess and is_file_processed(path):
            logger.info("File already processed, skipping")
            details.append(f"Already loaded, skipped: {name}")
            continue
        try:
            rows = process_file(str(path))
            logger.info(f"Inserted {rows} rows from {name}")
            details.append(f"Loaded {name} ({rows} rows)")
            loaded += 1
        except Exception as e:
            logger.warning(f"Error processing file {name}: {e}")
            details.append(f"Failed {name}: {e}")
    return Result(f"Loaded {loaded} of {len(paths)} file(s)", details=details)


def clear_database(progress=_no_progress) -> Result:
    """Delete every row from raw_data (supplier emails are kept)."""
    clear_raw_data()
    logger.info("Database cleared: all rows removed from raw_data")
    return Result("Database cleared (supplier emails kept)")


def _supplier_pdf(supplier: str, report_month: date, folder: Path) -> Path:
    """One supplier's compliance PDF. Runs on a render thread with its own browser."""
    origin_country = get_supplier_kpis(supplier, report_month).get("origin_country")
    region_folder = folder / report_region((origin_country or "").split(","))
    region_folder.mkdir(parents=True, exist_ok=True)
    output_path = region_folder / f"{safe_filename(supplier)}_{report_month:%B_%Y}.pdf"

    html = render_report(supplier, report_month)
    # Drop the old copy first so a failed run never leaves a stale report behind.
    output_path.unlink(missing_ok=True)
    html_to_pdf(html, str(output_path), header_footer=True)
    return output_path


def generate_supplier_reports(report_month: date, suppliers: list[str] | None = None,
                              progress=_no_progress) -> Result:
    """One compliance PDF per supplier (all with data in the month unless `suppliers`
    is given), rendered PDF_WORKERS at a time, under <month>/Supplier_Reports/<BD or CN>_Region/.
    The PDFs made are also zipped into Supplier_Reports_<Month>_<Year>.zip in the month folder,
    or Selected_Supplier_Reports_<Month>_<Year>.zip when `suppliers` is given, so a run for a
    few suppliers never replaces the full month's zip."""
    prefix = "Selected_Supplier_Reports" if suppliers else "Supplier_Reports"
    suppliers = suppliers or get_suppliers_for_month(report_month)
    if not suppliers:
        return Result(f"No suppliers with data in {report_month:%B %Y}")

    folder = config.month_folder(report_month) / config.SUPPLIER_REPORTS
    logger.info(f"Starting report generation for {len(suppliers)} suppliers")
    todo, finished, stop = queue.SimpleQueue(), queue.SimpleQueue(), threading.Event()
    for supplier in suppliers:
        todo.put(supplier)

    def worker():
        # Each thread has its own browser (pdf.py), closed here in the same thread.
        try:
            while not stop.is_set():
                try:
                    supplier = todo.get_nowait()
                except queue.Empty:
                    return
                try:
                    finished.put((supplier, _supplier_pdf(supplier, report_month, folder), None))
                except Exception as e:
                    finished.put((supplier, None, e))
        finally:
            close_browser()

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(min(PDF_WORKERS, len(suppliers)))]
    for w in workers:
        w.start()
    generated, details, made = 0, [], []
    progress(0, len(suppliers), "Starting renderers")
    try:
        for done in range(1, len(suppliers) + 1):
            supplier, path, error = finished.get()
            if error is None:
                logger.info(f"Report saved: {path}")
                generated += 1
                made.append(path)
            else:
                logger.error(f"Error generating report for {supplier}: {error}")
                details.append(f"Skipped {supplier}: {error}")
            progress(done, len(suppliers), supplier)  # raises if cancelled
    finally:
        stop.set()  # on cancel: workers finish their current supplier, then stop
        for w in workers:
            w.join()

    archive = config.month_folder(report_month) / f"{prefix}_{report_month:%B_%Y}.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path in made:
            z.write(path, path.relative_to(folder))

    summary = f"Generated {generated} reports, {len(details)} skipped"
    logger.info(summary)
    return Result(summary, files=[archive], folder=folder, details=details)


def generate_summary_report(report_month: date, progress=_no_progress) -> Result:
    progress(0, 1, "Building the workbook")
    wb = render_summary_excel(report_month)
    path = summary_path(report_month)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    logger.info(f"Summary report saved: {path}")
    return Result(f"Summary workbook for {report_month:%B %Y}", files=[path])


def generate_kpi_report(report_month: date, progress=_no_progress) -> Result:
    """Raises ValueError when the month has no data."""
    progress(0, 1, "Rendering the PDF")
    html = render_kpi_report(report_month)
    path = kpi_path(report_month)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    try:
        html_to_pdf(html, str(path), header_footer=True)
    finally:
        # Playwright's sync API is bound to the thread that started it.
        close_browser()
    logger.info(f"KPI report saved: {path}")
    return Result(f"KPI report for {report_month:%B %Y}", files=[path])


def extract_supplier_data(report_month: date, progress=_no_progress) -> Result:
    progress(0, 1, "Writing one workbook per supplier")
    folder = extract_by_supplier(report_month.year, report_month.month)
    archive = config.month_folder(report_month) / f"Supplier_Data_{report_month:%B_%Y}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(folder.glob("*/*.xlsx")):
            z.write(path, path.relative_to(folder))
    return Result(f"Supplier data for {report_month:%B %Y}", files=[archive], folder=folder)


def extract_all_supplier_data(report_month: date, progress=_no_progress) -> Result:
    """Raises FileNotFoundError when the month has no data."""
    progress(0, 1, "Combining the month's data")
    path = extract_monthly(report_month.year, report_month.month)
    return Result(f"All supplier data for {report_month:%B %Y}", files=[path])


def import_emails(path, progress=_no_progress) -> Result:
    count = import_supplier_emails(path)
    logger.info(f"Imported emails for {count} suppliers")
    return Result(f"Updated emails for {count} suppliers")


def supplier_list() -> list[dict]:
    """Every supplier with transaction data or stored emails, by name: its emails,
    and its region overall and in each month with data ('YYYY-MM' -> region).
    Emails are matched case-insensitively; email-only suppliers have no region."""
    emails = get_supplier_emails_map()
    by_supplier: dict[str, dict[str | None, list[str]]] = {}
    for supplier, month, countries in get_supplier_countries_by_month():
        by_supplier.setdefault(supplier, {})[month] = countries

    suppliers = [{
        "name": name,
        "emails": emails.get(name.strip().lower(), ""),
        "region": report_region(c for countries in months.values() for c in countries),
        "months": {m: report_region(countries) for m, countries in sorted(months.items()) if m},
    } for name, months in by_supplier.items()]
    known = {name.strip().lower() for name in by_supplier}
    suppliers += [{"name": name, "emails": value, "region": None, "months": {}}
                  for name, value in emails.items() if name not in known]
    return sorted(suppliers, key=lambda s: s["name"].lower())


def save_supplier_emails(supplier: str, emails: str) -> str:
    """Replace one supplier's emails; blank removes them. Returns the stored list."""
    addresses = split_emails(emails)
    set_supplier_emails({supplier: addresses})
    logger.info(f"Saved {len(addresses)} email(s) for {supplier}")
    return ", ".join(addresses)


def supplier_emails_workbook() -> Workbook:
    """Every supplier and its emails, in the layout import_supplier_emails reads."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Supplier Emails"
    ws.append(["Supplier Name", "Email"])
    for supplier in supplier_list():
        ws.append([supplier["name"], supplier["emails"]])
    ws.column_dimensions["A"].width = 60
    ws.column_dimensions["B"].width = 80
    return wb


def tail_log(lines: int = 50) -> list[str]:
    try:
        return config.LOG_FILE.read_text(errors="replace").splitlines()[-lines:]
    except FileNotFoundError:
        return []


def _check_region(region: str) -> None:
    if region not in ENABLED_REGIONS:
        raise ValueError(f"Email sending isn't enabled for region {region}")
    if not mailer.configured():
        raise RuntimeError("Email sending isn't set up yet.")


def _supplier_message(supplier: str, report_month: date, to: list[str], folder: Path, subject_prefix: str = "") -> dict:
    """The Graph message for ONE supplier: its own PDF and workbook, plus the logos."""
    pdf = _supplier_pdf(supplier, report_month, folder)
    stem = f"{safe_filename(supplier)}_{report_month:%B_%Y}"
    attachments = [
        mailer.Attachment(f"{stem}.pdf", "application/pdf", pdf.read_bytes()),
        mailer.Attachment(f"{stem}.xlsx",
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          supplier_workbook(supplier, report_month)),
        *logo_attachments(),
    ]
    return mailer.build_message(to, subject_prefix + email_subject(supplier, report_month),
                                render_email(supplier, report_month), attachments)


def _close_browser_quietly() -> None:
    try:
        close_browser()
    except Exception:
        logger.warning("close_browser failed", exc_info=True)


def _log_send(report_month, supplier, region, emails, status, outcome, error=None, reraise=True, lost=None) -> None:
    """log_email, but a DB failure names what happened so nobody sends this supplier again.

    `lost` ("was emailed"...) makes it a job-failing error the user sees."""
    try:
        log_email(report_month, supplier, region, emails, status, **({"error": error} if error else {}))
    except Exception as e:
        logger.error(f"{outcome}: {supplier} {report_month:%B %Y}", exc_info=True)
        if lost:
            raise RuntimeError(f"{supplier} {lost} but could not be recorded ({e}). "
                               "Check Sent Items before sending again.") from e
        if reraise:
            raise


def send_supplier_emails(report_month: date, region: str, resend: bool = False,
                         progress=_no_progress) -> Result:
    """Email each supplier in the region its own PDF and workbook, one at a time.

    Every attempted supplier is logged exactly once. resend=True also mails
    suppliers already sent. A bad address or render failure fails only that
    supplier; bad credentials (AuthError) stop the whole job.
    """
    _check_region(region)
    plan = plan_recipients(report_month, region)
    resendable = [s for s in plan["already_sent"] if s["emails"]] if resend else []
    todo = plan["to_send"] + resendable
    todo.sort(key=lambda t: t["supplier"].lower())
    details = [f"Skipped {s['supplier']}: {s['reason']}" for s in plan["skipped"]]
    if resend:
        details += [f"Skipped {s['supplier']}: No email address on the Suppliers page"
                    for s in plan["already_sent"] if not s["emails"]]
    if not resend:
        details += [f"Already sent {s['supplier']}: not sent again" for s in plan["already_sent"]]
    sent = failed = unknown = 0
    pause_first = False  # a send was attempted, so pace the next one
    skipped = len(plan["skipped"]) + (len(plan["already_sent"]) - len(resendable) if resend else 0)
    n = len(todo)
    folder = Path(tempfile.mkdtemp())
    try:
        for i, entry in enumerate(todo):
            supplier, emails = entry["supplier"], entry["emails"]
            try:
                progress(i, n, supplier)  # the cancel point; a send in flight always finishes and is logged
            except Cancelled as c:
                c.result = Result(f"Sent {sent} of {n} (cancelled)", details=details)
                raise
            if not resend and supplier in email_statuses(report_month):
                skipped += 1
                details.append(f"Skipped {supplier}: already sent (found in the send log)")
                continue
            if pause_first:
                _pause(SEND_PAUSE)  # only ahead of a real send: never after the last or after a skip
            pause_first = False
            try:
                message = _supplier_message(supplier, report_month, emails, folder)
                size = mailer.request_size(message)
                if size > MAX_REQUEST_BYTES:
                    raise mailer.MailError(f"attachments too large ({size / 1_000_000:.1f} MB)")
                pause_first = True
                mailer.send_mail(message)
            except mailer.AuthError as e:
                _log_send(report_month, supplier, region, emails, "failed", "failed (auth), not logged",
                          str(e), reraise=False)
                raise
            except mailer.SendUnknown as e:
                _log_send(report_month, supplier, region, emails, "unknown", "unknown send, not logged", str(e),
                          lost="may have been emailed")
                unknown += 1
                details.append(f"Unknown {supplier}: {e}; check Sent Items before sending again")
            except Exception as e:
                logger.exception(f"Email to {supplier} failed")
                _log_send(report_month, supplier, region, emails, "failed", "failed, not logged", str(e))
                failed += 1
                details.append(f"Failed {supplier}: {e}")
            else:
                _log_send(report_month, supplier, region, emails, "sent", "sent but not logged", lost="was emailed")
                sent += 1
        try:
            progress(n, n, "Done")
        except Cancelled:
            pass  # every supplier was already handled; a late Cancel must not hide the result
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        _close_browser_quietly()
    extra = f", unknown {unknown}" if unknown else ""
    return Result(f"Sent {sent}, failed {failed}, skipped {skipped}{extra}", details=details)


def send_test_email(report_month: date, region: str, to: str, progress=_no_progress) -> Result:
    """Send one supplier's real email to `to` only, subject marked [TEST]. Logs nothing."""
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to or ""):
        raise ValueError("Enter one email address for the test.")
    _check_region(region)
    plan = plan_recipients(report_month, region)
    pool = plan["to_send"] or sorted(plan["already_sent"] + plan["skipped"], key=lambda t: t["supplier"])
    if not pool:
        raise ValueError(f"No {region} suppliers with lines in {report_month:%B %Y}")
    supplier = pool[0]["supplier"]
    progress(0, 1, supplier)
    folder = Path(tempfile.mkdtemp())
    try:
        message = _supplier_message(supplier, report_month, [to], folder, "[TEST] ")
        size = mailer.request_size(message)
        if size > MAX_REQUEST_BYTES:
            raise ValueError(f"attachments too large ({size / 1_000_000:.1f} MB)")
        mailer.send_mail(message)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        _close_browser_quietly()
    return Result(f"Test email for {supplier} sent to {to}")
