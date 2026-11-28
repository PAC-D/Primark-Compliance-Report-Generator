from datetime import date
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
