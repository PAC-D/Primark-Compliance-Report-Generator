import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tps import actions


@pytest.fixture(autouse=True)
def temp_output(tmp_path):
    """Nothing here may write to the real output/ folder."""
    out = tmp_path / "output"
    with patch("tps.config.OUTPUT_DIR", out):
        yield out


class TestLoadTransactionFiles:
    @pytest.fixture
    def files(self, tmp_path):
        paths = [tmp_path / "a.xlsx", tmp_path / "b.xlsx"]
        for p in paths:
            p.touch()
        return paths

    def _load(self, files, **kwargs):
        with patch("tps.actions.is_file_processed", side_effect=lambda p: Path(p).name == "a.xlsx"), \
             patch("tps.actions.process_file", return_value=10) as process:
            result = actions.load_transaction_files(files, **kwargs)
        return result, [Path(c.args[0]).name for c in process.call_args_list]

    def test_skips_already_loaded_files(self, files):
        result, processed = self._load(files)
        assert processed == ["b.xlsx"]
        assert result.summary == "Loaded 1 of 2 file(s)"
        assert "Already loaded, skipped: a.xlsx" in result.details

    def test_reprocess_loads_everything(self, files):
        result, processed = self._load(files, reprocess=True)
        assert processed == ["a.xlsx", "b.xlsx"]

    def test_one_bad_file_does_not_stop_the_rest(self, files):
        with patch("tps.actions.is_file_processed", return_value=False), \
             patch("tps.actions.process_file", side_effect=[ValueError("bad sheet"), 5]):
            result = actions.load_transaction_files(files)
        assert result.summary == "Loaded 1 of 2 file(s)"
        assert "Failed a.xlsx: bad sheet" in result.details


def test_clear_database_keeps_supplier_emails():
    with patch("tps.actions.clear_raw_data") as clear:
        result = actions.clear_database()
    clear.assert_called_once()
    assert result.summary == "Database cleared (supplier emails kept)"


def test_supplier_list_has_region_per_month_and_email_only_suppliers():
    countries = [("ACME", "2026-07", ["Bangladesh"]), ("ACME", "2026-08", ["China"]),
                 ("Bolt", "2026-08", ["India", "Pakistan"]), ("Crane", None, ["China"])]
    emails = {"acme": "a@x.com, b@x.com", "old supplier": "o@x.com"}
    with patch("tps.actions.get_supplier_countries_by_month", return_value=countries), \
         patch("tps.actions.get_supplier_emails_map", return_value=emails):
        suppliers = actions.supplier_list()

    assert suppliers == [
        # Overall region uses every country ever: BD + CN counts as CN, like the reports.
        {"name": "ACME", "emails": "a@x.com, b@x.com", "region": "CN_Region",
         "months": {"2026-07": "BD_Region", "2026-08": "CN_Region"}},
        {"name": "Bolt", "emails": "", "region": "BD_Region", "months": {"2026-08": "BD_Region"}},
        {"name": "Crane", "emails": "", "region": "CN_Region", "months": {}},
        {"name": "old supplier", "emails": "o@x.com", "region": None, "months": {}},
    ]


def test_save_supplier_emails_returns_the_cleaned_list():
    with patch("tps.actions.set_supplier_emails") as store:
        assert actions.save_supplier_emails("ACME", " a@x.com;b@x.com, ") == "a@x.com, b@x.com"
    store.assert_called_once_with({"ACME": ["a@x.com", "b@x.com"]})


class TestSupplierReports:
    def test_writes_region_folders_and_collects_failures(self, temp_output):
        def render(supplier, month):
            if supplier == "BAD LTD":
                raise RuntimeError("boom")
            return "<p>"

        progress = MagicMock()
        with patch("tps.actions.get_suppliers_for_month", return_value=["ACME", "BAD LTD"]), \
             patch("tps.actions.get_supplier_kpis", return_value={"origin_country": "Bangladesh, China"}), \
             patch("tps.actions.render_report", side_effect=render), \
             patch("tps.actions.html_to_pdf",
                   side_effect=lambda html, path, **kw: Path(path).write_bytes(b"%PDF")) as pdf, \
             patch("tps.actions.close_browser"):
            result = actions.generate_supplier_reports(date(2026, 7, 1), progress=progress)

        folder = temp_output / "2026_July" / "Supplier_Reports"
        pdf.assert_called_once_with("<p>", str(folder / "CN_Region" / "ACME_July_2026.pdf"), header_footer=True)
        archive = temp_output / "2026_July" / "Supplier_Reports_July_2026.zip"
        assert result.files == [archive]
        with zipfile.ZipFile(archive) as z:
            assert z.namelist() == ["CN_Region/ACME_July_2026.pdf"]
        assert result.folder == folder
        assert result.summary == "Generated 1 reports, 1 skipped"
        assert result.details == ["Skipped BAD LTD: boom"]
        assert progress.call_args_list[-1].args[:2] == (2, 2)

    def test_cancel_stops_handing_out_suppliers(self, temp_output):
        class Stop(Exception):
            pass

        def progress(done, total, message):
            if done == 1:
                raise Stop  # what the job runner does after Cancel

        suppliers = [f"S{i}" for i in range(40)]
        with patch("tps.actions.PDF_WORKERS", 1), \
             patch("tps.actions.get_suppliers_for_month", return_value=suppliers), \
             patch("tps.actions.get_supplier_kpis", return_value={"origin_country": "India"}), \
             patch("tps.actions.render_report", return_value="<p>"), \
             patch("tps.actions.html_to_pdf") as pdf, \
             patch("tps.actions.close_browser"):
            with pytest.raises(Stop):
                actions.generate_supplier_reports(date(2026, 7, 1), progress=progress)
        assert pdf.call_count < len(suppliers)

    def test_only_the_given_suppliers_are_rendered(self, temp_output):
        with patch("tps.actions.get_suppliers_for_month", return_value=["ACME", "BOLT"]) as all_, \
             patch("tps.actions.get_supplier_kpis", return_value={"origin_country": "India"}), \
             patch("tps.actions.render_report", return_value="<p>") as render, \
             patch("tps.actions.html_to_pdf", side_effect=lambda html, path, **kw: Path(path).write_bytes(b"%PDF")), \
             patch("tps.actions.close_browser"):
            result = actions.generate_supplier_reports(date(2026, 7, 1), ["BOLT"])
        all_.assert_not_called()
        assert [c.args[0] for c in render.call_args_list] == ["BOLT"]
        # a selected run has its own zip; the full month's Supplier_Reports zip is left alone
        assert result.files == [temp_output / "2026_July" / "Selected_Supplier_Reports_July_2026.zip"]
        assert not (temp_output / "2026_July" / "Supplier_Reports_July_2026.zip").exists()

    def test_month_without_suppliers(self):
        with patch("tps.actions.get_suppliers_for_month", return_value=[]):
            result = actions.generate_supplier_reports(date(2026, 9, 1))
        assert result.summary == "No suppliers with data in September 2026"


class TestKpiReport:
    def test_writes_pdf(self, temp_output):
        with patch("tps.actions.render_kpi_report", return_value="<html>KPI</html>"), \
             patch("tps.actions.html_to_pdf") as pdf, \
             patch("tps.actions.close_browser"):
            result = actions.generate_kpi_report(date(2026, 6, 1))
        path = temp_output / "2026_June" / "KPI_Report_June_2026.pdf"
        pdf.assert_called_once_with("<html>KPI</html>", str(path), header_footer=True)
        assert result.files == [path]

    def test_no_data_raises(self):
        with patch("tps.actions.render_kpi_report", side_effect=ValueError("No data available")), \
             patch("tps.actions.html_to_pdf") as pdf:
            with pytest.raises(ValueError, match="No data"):
                actions.generate_kpi_report(date(2026, 6, 1))
        pdf.assert_not_called()


def test_summary_report_saved_to_output(temp_output):
    workbook = MagicMock()
    with patch("tps.actions.render_summary_excel", return_value=workbook):
        result = actions.generate_summary_report(date(2026, 8, 1))
    path = temp_output / "2026_August" / "Summary_Report_August_2026.xlsx"
    workbook.save.assert_called_once_with(path)
    assert result.files == [path]


def test_latest_data_month_falls_back_to_config_default():
    with patch("tps.actions.get_latest_data_month", return_value=None), \
         patch("tps.actions.get_report_month", return_value=date(2026, 9, 1)):
        assert actions.latest_data_month() == date(2026, 9, 1)


def test_tail_log(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("\n".join(f"line {i}" for i in range(80)))
    with patch("tps.config.LOG_FILE", log):
        assert actions.tail_log(3) == ["line 77", "line 78", "line 79"]
    with patch("tps.config.LOG_FILE", tmp_path / "missing.log"):
        assert actions.tail_log() == []


def test_month_status_reads_the_month_folder(temp_output):
    month = temp_output / "2026_August"
    (month / "Supplier_Reports" / "BD_Region").mkdir(parents=True)
    (month / "Supplier_Reports" / "BD_Region" / "A_August_2026.pdf").write_bytes(b"%PDF")
    (month / "Supplier_Reports" / "BD_Region" / "B_August_2026.pdf").write_bytes(b"%PDF")
    (month / "KPI_Report_August_2026.pdf").write_bytes(b"%PDF")

    with patch("tps.actions.get_summary_sources", return_value={"total_suppliers": 2, "total_factories": 3}):
        status = actions.month_status(date(2026, 8, 1))

    assert status["total_suppliers"] == 2
    assert status["outputs"]["supplier-reports"]["count"] == 2
    assert status["outputs"]["kpi"]["file"] == month / "KPI_Report_August_2026.pdf"
    assert status["outputs"]["kpi"]["updated"].endswith("+00:00")
    assert status["outputs"]["summary"] is None
    assert status["outputs"]["extract"] is None
    assert status["outputs"]["all-supplier-data"] is None


def test_month_status_counts_the_combined_workbook_on_its_own(temp_output):
    combined = temp_output / "2026_August" / "Supplier_Data" / "All_Suppliers_Aug_2026.xlsx"
    combined.parent.mkdir(parents=True)
    combined.write_bytes(b"xlsx")

    with patch("tps.actions.get_summary_sources", return_value={"total_suppliers": 0, "total_factories": 0}):
        outputs = actions.month_status(date(2026, 8, 1))["outputs"]

    assert outputs["all-supplier-data"]["file"] == combined
    assert outputs["extract"] is None  # not one of the per-supplier workbooks


def test_all_supplier_data_offers_the_combined_workbook(temp_output):
    path = temp_output / "All_Suppliers_Aug_2026.xlsx"
    with patch("tps.actions.extract_monthly", return_value=path) as extract:
        result = actions.extract_all_supplier_data(date(2026, 8, 1))
    extract.assert_called_once_with(2026, 8)
    assert result.files == [path]


def test_supplier_data_offers_a_zip_of_the_workbooks(temp_output):
    folder = temp_output / "2026_August" / "Supplier_Data"
    (folder / "BD_Region").mkdir(parents=True)
    (folder / "BD_Region" / "A_August_2026.xlsx").write_bytes(b"x")
    with patch("tps.actions.extract_by_supplier", return_value=folder):
        result = actions.extract_supplier_data(date(2026, 8, 1))
    assert result.files == [temp_output / "2026_August" / "Supplier_Data_August_2026.zip"]
    with zipfile.ZipFile(result.files[0]) as z:
        assert z.namelist() == ["BD_Region/A_August_2026.xlsx"]


def test_supplier_pdf_without_origin_country_goes_to_cn(temp_output):
    with patch("tps.actions.get_supplier_kpis", return_value={"origin_country": None}), \
         patch("tps.actions.render_report", return_value="<p>"), \
         patch("tps.actions.html_to_pdf"):
        path = actions._supplier_pdf("ACME", date(2026, 7, 1), temp_output)
    assert path.parent.name == "CN_Region"


class TestSupplierEmails:
    M = date(2026, 10, 1)

    @pytest.fixture
    def env(self):
        def fake_pdf(supplier, month, folder):
            p = Path(folder) / f"{supplier}.pdf"
            p.write_bytes(b"pdf-" + supplier.encode())
            return p

        plan = {"to_send": [{"supplier": "Alpha", "emails": ["a1@x.com", "a2@x.com"]},
                            {"supplier": "Beta", "emails": ["b@x.com"]}],
                "skipped": [{"supplier": "Gamma", "reason": "No email address on the Suppliers page"}],
                "already_sent": [{"supplier": "Done", "emails": ["d@x.com"], "status": "sent", "sent_at": "x"}]}
        with patch("tps.actions.mailer.configured", return_value=True), \
             patch("tps.actions.plan_recipients", return_value=plan) as pr, \
             patch("tps.actions._supplier_pdf", side_effect=fake_pdf) as pdf, \
             patch("tps.actions.supplier_workbook", return_value=b"xlsx") as wb, \
             patch("tps.actions.mailer.deliver") as send, \
             patch("tps.actions.log_email") as log, \
             patch("tps.actions.email_statuses", return_value={}) as statuses, \
             patch("tps.actions._pause") as pause, \
             patch("tps.actions.logo_attachments", return_value=[
                 actions.mailer.Attachment("pacd-logo.png", "image/png", b"l1", "pacd-logo"),
                 actions.mailer.Attachment("primark-logo.png", "image/png", b"l2", "primark-logo")]), \
             patch("tps.actions.close_browser") as close:
            yield MagicMock(plan=plan, pr=pr, pdf=pdf, fake_pdf=fake_pdf, wb=wb, send=send, log=log,
                            statuses=statuses, pause=pause, close=close)

    def _run(self, **kw):
        return actions.send_supplier_emails(self.M, "BD", **kw)

    def test_sends_each_supplier_with_its_own_files_and_logs(self, env):
        import base64
        result = self._run()
        assert result.summary == "Sent 2, failed 0, skipped 1"
        msgs = [c.args[0]["message"] for c in env.send.call_args_list]
        logos = [a.name for a in actions.logo_attachments()]
        for msg, s, to in zip(msgs, ["Alpha", "Beta"], [["a1@x.com", "a2@x.com"], ["b@x.com"]]):
            assert [r["emailAddress"]["address"] for r in msg["toRecipients"]] == to
            assert [a["name"] for a in msg["attachments"]] == [f"{s}_October_2026.pdf", f"{s}_October_2026.xlsx", *logos]
            assert msg["subject"] == actions.email_subject(s, self.M)
        assert base64.b64decode(msgs[1]["attachments"][0]["contentBytes"]) == b"pdf-Beta"
        assert [c.args for c in env.log.call_args_list] == [
            (self.M, "Alpha", "BD", ["a1@x.com", "a2@x.com"], "sent"),
            (self.M, "Beta", "BD", ["b@x.com"], "sent")]
        assert env.pause.call_args == ((2.5,),)
        assert env.pause.call_count == 1

    def test_already_sent_is_excluded_unless_resend(self, env):
        self._run()
        assert env.send.call_count == 2
        env.send.reset_mock()
        result = self._run(resend=True)
        assert env.send.call_count == 3
        assert result.summary == "Sent 3, failed 0, skipped 1"

    def test_rechecks_log_right_before_each_send(self, env):
        env.statuses.side_effect = [{}, {"Beta": {"status": "sent", "sent_at": "x", "recipients": []}}]
        result = self._run()
        assert env.send.call_count == 1
        assert any("already sent" in d.lower() and "Beta" in d for d in result.details)
        assert env.pause.call_count == 0

    def test_bad_address_is_failed_and_job_continues(self, env):
        env.send.side_effect = [actions.mailer.MailError("Invalid recipient"), None]
        result = self._run()
        assert result.summary == "Sent 1, failed 1, skipped 1"
        assert "Failed Alpha: Invalid recipient" in result.details
        assert [c.args[1] for c in env.log.call_args_list] == ["Alpha", "Beta"]
        assert env.log.call_args_list[0].args[4] == "failed"
        assert env.log.call_args_list[0].kwargs == {"error": "Invalid recipient"}

    def test_pdf_failure_is_failed_and_job_continues(self, env):
        def pdf(s, m, f):
            if s == "Alpha":
                raise RuntimeError("render died")
            return env.fake_pdf(s, m, f)

        env.pdf.side_effect = pdf
        result = self._run()
        assert "Failed Alpha: render died" in result.details
        assert env.send.call_count == 1
        assert [c.args[4] for c in env.log.call_args_list] == ["failed", "sent"]

    def test_too_large_comes_from_deliver(self, env):
        msg = "attachments too large (12.3 MB, limit 10 MB)"
        env.send.side_effect = [actions.mailer.MailError(msg), None]
        result = self._run()
        assert f"Failed Alpha: {msg}" in result.details
        assert env.log.call_args_list[0].args[4] == "failed"
        assert env.log.call_args_list[0].kwargs == {"error": msg}

    def test_readwrite_missing_fails_only_that_supplier(self, env):
        env.send.side_effect = [actions.mailer.MailError(actions.mailer.READWRITE_MSG), None]
        result = self._run()
        assert result.summary == "Sent 1, failed 1, skipped 1"
        assert f"Failed Alpha: {actions.mailer.READWRITE_MSG}" in result.details
        assert [c.args[4] for c in env.log.call_args_list] == ["failed", "sent"]
        assert env.log.call_args_list[0].kwargs == {"error": actions.mailer.READWRITE_MSG}

    def test_timeout_logs_unknown(self, env):
        env.send.side_effect = [actions.mailer.SendUnknown("timed out"), None]
        result = self._run()
        assert env.log.call_args_list[0].args[4] == "unknown"
        assert any(d.startswith("Unknown Alpha") and "Sent Items" in d and "delete the leftover draft in Drafts" in d for d in result.details)
        assert result.summary == "Sent 1, failed 0, skipped 1, unknown 1"

    def test_sent_but_not_logged_is_reported_in_the_log(self, env, caplog):
        env.log.side_effect = RuntimeError("db locked")
        with pytest.raises(RuntimeError, match="db locked"):
            self._run()
        assert "sent but not logged: Alpha October 2026" in caplog.text

    def test_sent_but_not_logged_fails_the_job_naming_the_supplier(self, env):
        env.log.side_effect = RuntimeError("db locked")
        with pytest.raises(RuntimeError, match=r"Alpha was emailed but could not be recorded \(db locked\)\. Check Sent Items"):
            self._run()

    def test_unknown_but_not_logged_fails_the_job_naming_the_supplier(self, env):
        env.send.side_effect = actions.mailer.SendUnknown("timed out")
        env.log.side_effect = RuntimeError("db locked")
        with pytest.raises(RuntimeError, match=r"Alpha may have been emailed but could not be recorded \(db locked\)"):
            self._run()

    def test_resend_never_sends_already_sent_without_addresses(self, env):
        env.plan["already_sent"].append({"supplier": "Nomail", "emails": [], "status": "sent", "sent_at": "x"})
        result = self._run(resend=True)
        assert [c.args[0]["message"]["subject"] for c in env.send.call_args_list] == [
            actions.email_subject(s, self.M) for s in ("Alpha", "Beta", "Done")]
        assert result.summary == "Sent 3, failed 0, skipped 2"
        assert "Skipped Nomail: No email address on the Suppliers page" in result.details

    def test_send_order_is_case_insensitive(self, env):
        env.plan["to_send"] = [{"supplier": "beta", "emails": ["b@x.com"]}, {"supplier": "Zed", "emails": ["z@x.com"]}]
        self._run()
        assert [c.args[1] for c in env.log.call_args_list] == ["beta", "Zed"]

    def test_progress_reaches_the_end(self, env):
        seen = []
        self._run(progress=lambda i, n, m: seen.append((i, n, m)))
        assert seen[-1] == (2, 2, "Done")

    def test_log_failure_does_not_hide_auth_error(self, env):
        env.send.side_effect = actions.mailer.AuthError(401)
        env.log.side_effect = RuntimeError("db locked")
        with pytest.raises(actions.mailer.AuthError):
            self._run()

    def test_auth_error_stops_the_job(self, env):
        env.send.side_effect = actions.mailer.AuthError(401)
        with pytest.raises(actions.mailer.AuthError):
            self._run()
        assert env.pdf.call_count == 1
        assert env.log.call_count == 1
        assert env.log.call_args.args[1] == "Alpha" and env.log.call_args.args[4] == "failed"
        env.close.assert_called()

    def test_cancel_keeps_partial_result(self, env):
        from tps.jobs import Cancelled

        def progress(i, n, msg):
            if i == 1:
                raise Cancelled

        with pytest.raises(Cancelled) as exc:
            self._run(progress=progress)
        assert exc.value.result.summary == "Sent 1 of 2 (cancelled)"
        assert env.send.call_count == 1

    def test_cancel_after_the_last_send_keeps_the_full_result(self, env):
        from tps.jobs import Cancelled

        def progress(i, n, msg):
            if i == n:  # Cancel clicked while the last supplier was being sent
                raise Cancelled

        result = self._run(progress=progress)
        assert result.summary.startswith("Sent 2, failed 0")
        assert env.send.call_count == 2

    def test_not_configured_refuses(self, env):
        with patch("tps.actions.mailer.configured", return_value=False):
            with pytest.raises(RuntimeError, match="Email sending isn't set up yet."):
                self._run()
        env.pr.assert_not_called()

    def test_region_must_be_enabled(self, env):
        with pytest.raises(ValueError):
            actions.send_supplier_emails(self.M, "CN")

    def test_close_browser_always_called(self, env):
        self._run()
        env.close.assert_called()
        env.close.reset_mock()
        env.pdf.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            self._run()
        env.close.assert_called()

    def test_temp_folder_is_removed(self, env):
        self._run()
        assert not Path(env.pdf.call_args.args[2]).exists()

    def test_test_send_uses_first_to_send_supplier_and_logs_nothing(self, env):
        result = actions.send_test_email(self.M, "BD", "me@pac-d.com")
        env.send.assert_called_once()
        msg = env.send.call_args.args[0]["message"]
        assert [r["emailAddress"]["address"] for r in msg["toRecipients"]] == ["me@pac-d.com"]
        assert msg["subject"] == "[TEST] " + actions.email_subject("Alpha", self.M)
        assert msg["attachments"][0]["name"] == "Alpha_October_2026.pdf"
        env.log.assert_not_called()
        env.close.assert_called()
        assert "me@pac-d.com" in result.summary

    def test_test_send_with_nobody_to_send_uses_first_with_lines(self, env):
        env.plan["to_send"] = []
        env.plan["skipped"] = [{"supplier": "Zed", "reason": "r"}]
        actions.send_test_email(self.M, "BD", "me@pac-d.com")
        assert env.send.call_args.args[0]["message"]["subject"].endswith("| Done | October 2026")

    def test_test_send_with_no_suppliers_raises(self, env):
        env.plan.update(to_send=[], skipped=[], already_sent=[])
        with pytest.raises(ValueError, match="No BD suppliers with lines in October 2026"):
            actions.send_test_email(self.M, "BD", "me@pac-d.com")

    def test_test_send_rejects_bad_address(self, env):
        with pytest.raises(ValueError, match="Enter one email address for the test."):
            actions.send_test_email(self.M, "BD", "a@x.com, b@x.com")
