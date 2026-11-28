from datetime import date
from unittest.mock import patch
from tps import supplier_email as se

M = date(2026, 10, 1)

def test_subject():
    assert se.email_subject("Tex International FOB", M) == (
        "Primark's Transit Packaging Optimization Program | TPS Compliance Monthly Report "
        "(Initial Lines Only) | Tex International FOB | October 2026")

def test_body_has_supplier_month_contacts_and_link():
    html = se.render_email("Tex International FOB", M)
    for text in ["Tex International FOB", "October 2026", "Please find attached your monthly TPS compliance report.",
                 "Rifath Jahan", "Packaging Coordinator", "mailto:RifathJahan@pac-d.com",
                 "Claire Xian", "Senior Packaging Service Coordinator", "mailto:clairexian@pac-d.com",
                 "https://primarkpkg.evcargotech.com/", 'src="cid:pacd-logo"', 'src="cid:primark-logo"',
                 "two (02) working days", "Approved but (After HoD)"]:
        assert text in html
    assert "I have attached" not in html

def test_supplier_name_is_escaped_in_body_not_subject():
    name = "M&S <Trading> / HK"
    assert "M&amp;S &lt;Trading&gt; / HK" in se.render_email(name, M)
    assert "<Trading>" not in se.render_email(name, M)
    assert name in se.email_subject(name, M)

def test_logos_are_inline():
    logos = se.logo_attachments()
    assert [(a.content_id, a.content_type) for a in logos] == [("pacd-logo", "image/png"), ("primark-logo", "image/png")]
    assert all(a.content[:4] == b"\x89PNG" for a in logos)


ROWS = [("Alpha Ltd", "2026-10", ["Bangladesh"]), ("beta co ", "2026-10", ["India", "Sri Lanka"]),
        ("Mixed", "2026-10", ["Bangladesh", "China"]), ("Gamma", "2026-10", ["Pakistan"]),
        ("Old", "2026-09", ["Bangladesh"]), ("Done", "2026-10", ["Turkey"])]
EMAILS = {"alpha ltd": "a@x.com; a2@x.com", "beta co": "b@x.com", "mixed": "m@x.com", "done": "d@x.com"}
SENT = {"Done": {"status": "sent", "sent_at": "2026-11-02T09:00:00+00:00", "recipients": "d@x.com"}}


def plan(month, region):
    with (
        patch("tps.supplier_email.get_supplier_countries_by_month", return_value=ROWS),
        patch("tps.supplier_email.get_supplier_emails_map", return_value=EMAILS),
        patch("tps.supplier_email.email_statuses", return_value=SENT),
    ):
        return se.plan_recipients(month, region)


def test_bd_plan():
    p = plan(M, "BD")
    assert p["to_send"] == [{"supplier": "Alpha Ltd", "emails": ["a@x.com", "a2@x.com"]},
                            {"supplier": "beta co ", "emails": ["b@x.com"]}]
    assert p["skipped"] == [{"supplier": "Gamma", "reason": "No email address on the Suppliers page"}]
    assert [s["supplier"] for s in p["already_sent"]] == ["Done"]
    assert p["already_sent"][0]["status"] == "sent"


def test_cn_plan_takes_mixed_suppliers():
    p = plan(M, "CN")
    assert p["to_send"] == [{"supplier": "Mixed", "emails": ["m@x.com"]}]
    assert p["skipped"] == [] and p["already_sent"] == []


def test_supplier_with_no_countries_is_skipped_under_bd_only():
    rows = ROWS + [("Nowhere", "2026-10", [])]
    for region in ("BD", "CN"):
        with (
            patch("tps.supplier_email.get_supplier_countries_by_month", return_value=rows),
            patch("tps.supplier_email.get_supplier_emails_map", return_value={"nowhere": "n@x.com"}),
            patch("tps.supplier_email.email_statuses", return_value={}),
        ):
            p = se.plan_recipients(M, region)
        got = [s for s in p["skipped"] if s["supplier"] == "Nowhere"]
        assert got == ([{"supplier": "Nowhere", "reason": "No origin country in the data"}] if region == "BD" else [])
        assert all(s["supplier"] != "Nowhere" for s in p["to_send"])
