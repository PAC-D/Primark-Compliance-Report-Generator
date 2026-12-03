"""PostgreSQL connection, schema and table maintenance."""

from datetime import date

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from tps.config import database_url

_engine = None


def get_engine():
    """The shared engine, built on first use so importing never needs DB settings."""
    global _engine
    if _engine is None:
        _engine = create_engine(database_url())
    return _engine


def get_session() -> Session:
    return sessionmaker(bind=get_engine())()


def init_db() -> None:
    """Drop and recreate raw_data; create supplier_emails if missing."""
    with get_engine().connect() as conn:
        conn.execute(text("DROP TABLE IF EXISTS raw_data CASCADE"))
        conn.execute(text("""
        CREATE TABLE raw_data (
            id SERIAL PRIMARY KEY,
            area TEXT,
            sub_area TEXT,
            origin_country TEXT,
            origin_port TEXT,
            supplier TEXT,
            factory TEXT,
            destination_po TEXT,
            kimball TEXT,
            colour_code TEXT,
            description TEXT,
            size TEXT,
            po_qty INTEGER,
            handover_date DATE,
            carton_matrix_code TEXT,
            units_per_carton INTEGER,
            carton_length_mm INTEGER,
            carton_width_mm INTEGER,
            carton_height_mm INTEGER,
            packaging_supplier TEXT,
            updated_date TIMESTAMPTZ,
            updated_by TEXT,
            approved_date TIMESTAMPTZ,
            approved_by TEXT,
            packaging_status TEXT,
            source_file TEXT,
            carton_type TEXT,
            cbm NUMERIC(10,4),
            density NUMERIC(10,2),
            compliance_status TEXT
        )
        """))
        conn.commit()
    init_supplier_emails_table()
    ensure_indexes()
    ensure_email_log()


def ensure_indexes() -> None:
    """Every report query filters on supplier and/or handover month; without these
    each one scans the whole table (measured: 8.7 s -> 0.12 s per supplier report)."""
    with get_engine().connect() as conn:
        conn.execute(text("CREATE INDEX IF NOT EXISTS raw_data_supplier_date_idx ON raw_data (supplier, handover_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS raw_data_handover_date_idx ON raw_data (handover_date)"))
        conn.commit()


def init_supplier_emails_table() -> None:
    """Creates the supplier_emails table if it doesn't exist."""
    with get_engine().connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS supplier_emails (
                id SERIAL PRIMARY KEY,
                supplier_name TEXT NOT NULL,
                email TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """))
        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS supplier_emails_supplier_email_idx
            ON supplier_emails (supplier_name, email)
        """))
        conn.commit()


def clear_raw_data() -> None:
    """Clears every transaction row. Supplier emails are kept: they are edited by hand."""
    with get_engine().connect() as conn:
        conn.execute(text("DELETE FROM raw_data"))
        conn.commit()


def set_supplier_emails(emails_by_supplier: dict[str, list[str]]) -> None:
    """Replace the stored emails of each given supplier, in one transaction; an
    empty list removes them. Other suppliers are untouched. Names are stored lowercased."""
    with get_engine().begin() as conn:
        for supplier, emails in emails_by_supplier.items():
            supplier = supplier.strip().lower()
            conn.execute(text("DELETE FROM supplier_emails WHERE supplier_name = :supplier"),
                         {"supplier": supplier})
            if emails:
                conn.execute(
                    text("INSERT INTO supplier_emails (supplier_name, email) VALUES (:supplier, :email) "
                         "ON CONFLICT DO NOTHING"),
                    [{"supplier": supplier, "email": email} for email in emails])


def ensure_email_log() -> None:
    """Creates the supplier_email_log table (one row per send attempt) if missing."""
    with get_engine().begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS supplier_email_log (
                id SERIAL PRIMARY KEY,
                report_month DATE NOT NULL,
                supplier TEXT NOT NULL,
                region TEXT NOT NULL,
                recipients TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS supplier_email_log_month_supplier_idx "
                          "ON supplier_email_log (report_month, supplier)"))


def log_email(report_month: date, supplier: str, region: str, recipients: list[str],
              status: str, error: str | None = None) -> None:
    with get_engine().begin() as conn:
        conn.execute(text("""
            INSERT INTO supplier_email_log (report_month, supplier, region, recipients, status, error)
            VALUES (:m, :s, :r, :rec, :st, :e)
        """), {"m": report_month, "s": supplier, "r": region, "rec": ", ".join(recipients), "st": status, "e": error})


def email_statuses(report_month: date) -> dict[str, dict]:
    """Latest sent/unknown row per supplier for the month; failed-only suppliers are left out."""
    with get_engine().begin() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT ON (supplier) supplier, status, sent_at, recipients
            FROM supplier_email_log
            WHERE report_month = :m AND status IN ('sent', 'unknown')
            ORDER BY supplier, sent_at DESC, id DESC
        """), {"m": report_month}).fetchall()
    return {r.supplier: {"status": r.status, "sent_at": r.sent_at.isoformat(), "recipients": r.recipients}
            for r in rows}


def email_failures(report_month: date) -> dict[str, str]:
    """Error of the latest row per supplier for the month, for suppliers whose latest row is 'failed'."""
    with get_engine().begin() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT ON (supplier) supplier, status, error
            FROM supplier_email_log
            WHERE report_month = :m
            ORDER BY supplier, sent_at DESC, id DESC
        """), {"m": report_month}).fetchall()
    return {r.supplier: r.error for r in rows if r.status == "failed"}


def email_summary(report_month: date) -> dict[str, dict]:
    """Per region with rows: last send time and distinct suppliers by their latest status."""
    with get_engine().begin() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT ON (region, supplier) region, supplier, status, sent_at
            FROM supplier_email_log WHERE report_month = :m
            ORDER BY region, supplier, sent_at DESC, id DESC
        """), {"m": report_month}).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        d = out.setdefault(r.region, {"last_sent": r.sent_at, "sent": 0, "failed": 0, "unknown": 0})
        d[r.status] += 1
        d["last_sent"] = max(d["last_sent"], r.sent_at)
    for d in out.values():
        d["last_sent"] = d["last_sent"].isoformat()
    return out
