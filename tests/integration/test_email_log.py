from datetime import date

from tps.db import email_statuses, email_summary, ensure_email_log, log_email

M = date(2026, 10, 1)


def test_log_statuses_and_summary():
    ensure_email_log()
    ensure_email_log()
    log_email(M, "Done", "BD", ["d@x.com"], "failed", "boom")
    log_email(M, "Done", "BD", ["d@x.com", "d2@x.com"], "sent")
    log_email(M, "Maybe", "BD", ["m@x.com"], "unknown", "timeout")
    st = email_statuses(M)
    assert set(st) == {"Done", "Maybe"}
    assert st["Done"]["status"] == "sent" and st["Done"]["recipients"] == "d@x.com, d2@x.com"
    assert st["Maybe"]["status"] == "unknown"
    s = email_summary(M)["BD"]
    assert (s["sent"], s["unknown"], s["failed"]) == (1, 1, 0)
