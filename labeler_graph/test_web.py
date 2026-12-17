"""Web app: access guard, rename on save, and the review log. No API calls."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_reader
import report
from tracelog import TraceLog
from web import create_app, parse_dates_field

HOST = {"base_url": "http://127.0.0.1:8765"}


def fake_state(path):
    return {
        "pdf_path": path,
        "route": "careful",
        "reasons": ["dates_mismatch"],
        "suggested_name": "Alma Testperson_PCS_2-23-26.pdf",
        "extraction": {"file_type": "PCS", "full_name": "Alma Testperson",
                       "dates": ["2026-02-23"]},
        "roster": {"read_name": "Alma Testperson", "final_name": "Alma Testperson",
                   "snapped": True, "score": 1.0, "runner_up": "", "runner_up_score": 0},
        "verification": {"file_type": "PCS", "full_name": "Alma Testperson",
                         "dates": ["2026-02-24"], "unsure_dates": 0,
                         "written_dates": ["2/24/26"]},
        "steps": [{"node": "extractor", "summary": {"input_tokens": 100, "output_tokens": 20},
                   "detail": {}}],
    }


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.folder = root / "scans"
        self.folder.mkdir()
        for n in ("scan1.pdf", "scan2.pdf", "notes.txt"):
            (self.folder / n).write_bytes(b"%PDF-1.4 test")
        self.log = root / "reviews.jsonl"
        patcher = patch.object(report, "REVIEW_LOG", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Name lists in the temp folder, never the real ones.
        self.clients = root / "clients.txt"
        self.employees = root / "names.txt"
        self.clients.write_text("Alma Testperson\nBruno Sample")
        self.employees.write_text("Cora Worker")
        for attr, path in (("CLIENTS_FILE", self.clients), ("NAMES_FILE", self.employees)):
            p = patch.object(ai_reader, attr, path)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.app = create_app(labeler=fake_state, trace=TraceLog(False, root / "traces"))
        self.client = self.app.test_client()
        self.headers = {"X-Labeler-Token": self.app.config["TOKEN"]}

    def call(self, method, path, body=None):
        return getattr(self.client, method)(path, json=body, headers=self.headers, **HOST)

    def load_folder(self):
        self.assertEqual(self.call("post", "/api/folder", {"folder": str(self.folder)}).json["added"],
                         2)
        for _ in range(100):
            items = self.call("get", "/api/items").json
            if all(i["status"] == "ready" for i in items):
                return items
            time.sleep(0.01)
        self.fail("labelling never finished")

    def test_api_needs_the_token_and_a_local_host(self):
        self.assertEqual(self.client.get("/api/items", **HOST).status_code, 403)
        bad = {"X-Labeler-Token": "nope"}
        self.assertEqual(self.client.get("/api/items", headers=bad, **HOST).status_code, 403)
        other = self.client.get("/api/items", headers=self.headers,
                                base_url="http://evil.example:8765")
        self.assertEqual(other.status_code, 403)
        self.assertEqual(self.call("get", "/api/items").status_code, 200)

    def test_page_carries_the_token(self):
        page = self.client.get("/", **HOST)
        self.assertIn(self.app.config["TOKEN"], page.get_data(as_text=True))

    def test_folder_loads_pdfs_once(self):
        items = self.load_folder()
        self.assertEqual(sorted(i["file"] for i in items), ["scan1.pdf", "scan2.pdf"])
        again = self.call("post", "/api/folder", {"folder": str(self.folder)}).json
        self.assertEqual((again["added"], again["already_listed"]), (0, 2))
        self.assertEqual(self.call("post", "/api/folder", {"folder": "/no/such"}).status_code, 400)

    def test_detail_shows_both_reads(self):
        item = self.load_folder()[0]
        detail = self.call("get", f"/api/items/{item['id']}").json
        self.assertEqual(detail["fields"], {"name": "Alma Testperson", "type": "PCS",
                                            "dates": "2/23/26"})
        self.assertEqual(detail["verifier"]["dates"], "2/24/26")
        self.assertEqual(self.call("get", "/api/items/999").status_code, 404)

    def test_save_renames_and_logs_without_names(self):
        first, second = self.load_folder()
        self.call("get", f"/api/items/{first['id']}")
        resp = self.call("post", f"/api/items/{first['id']}/save",
                         {"name": "alma testperson", "type": "PCS", "dates": "2/24/26"})
        self.assertEqual(resp.json["file"], "Alma Testperson_PCS_2-24-26.pdf")
        self.assertTrue((self.folder / "Alma Testperson_PCS_2-24-26.pdf").exists())

        # Same name again gets a (2) suffix, like the desktop app.
        resp = self.call("post", f"/api/items/{second['id']}/save",
                         {"name": "Alma Testperson", "type": "PCS", "dates": "2/24/26"})
        self.assertEqual(resp.json["file"], "Alma Testperson_PCS_2-24-26 (2).pdf")

        text = self.log.read_text()
        for secret in ("Alma", "Testperson", "2-24-26", "scan"):
            self.assertNotIn(secret, text)
        first_review = json.loads(text.splitlines()[0])
        self.assertEqual(first_review["edited"], ["dates"])
        self.assertEqual(first_review["route"], "careful")
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

        stats = self.call("get", "/api/stats").json
        self.assertEqual((stats["reviewed"], stats["lanes"]["careful"]["fixed"]), (2, 2))

    def pdfs(self):
        return sorted(p.name for p in self.folder.glob("*.pdf"))

    def save(self, item_id, dates, name="Alma Testperson"):
        return self.call("post", f"/api/items/{item_id}/save",
                         {"name": name, "type": "PCS", "dates": dates})

    def test_saving_again_renames_the_same_file(self):
        first, _ = self.load_folder()
        self.save(first["id"], "2/23/26")
        resp = self.save(first["id"], "2/24/26")
        self.assertEqual(resp.json["file"], "Alma Testperson_PCS_2-24-26.pdf")
        self.assertEqual(self.pdfs(), ["Alma Testperson_PCS_2-24-26.pdf", "scan2.pdf"])

        # Reopened, the form shows what was saved; the table keeps the extractor's read.
        detail = self.call("get", f"/api/items/{first['id']}").json
        self.assertEqual(detail["fields"]["dates"], "2/24/26")
        self.assertEqual(detail["extractor"]["dates"], "2/23/26")

        # Only capitals change: renamed in place, no " (2)".
        resp = self.save(first["id"], "2/24/26", name="ALMA TESTPERSON")
        self.assertEqual(len(self.pdfs()), 2)
        self.assertNotIn("(2)", resp.json["file"])

        # Counted once in the stats, as its latest save (dates changed).
        reviews = report.load_reviews()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["edited"], ["dates"])

    def test_undo_puts_the_old_name_back(self):
        first, _ = self.load_folder()
        self.assertEqual(self.call("post", f"/api/items/{first['id']}/undo").status_code, 400)

        self.save(first["id"], "2/23/26")
        self.save(first["id"], "2/24/26")
        resp = self.call("post", f"/api/items/{first['id']}/undo")
        self.assertEqual((resp.json["file"], resp.json["status"]),
                         ("Alma Testperson_PCS_2-23-26.pdf", "renamed"))
        self.assertEqual(report.load_reviews()[0]["edited"], [])  # back to the first save

        resp = self.call("post", f"/api/items/{first['id']}/undo")
        self.assertEqual((resp.json["file"], resp.json["status"]), ("scan1.pdf", "ready"))
        self.assertEqual(self.pdfs(), ["scan1.pdf", "scan2.pdf"])
        self.assertEqual(report.load_reviews(), [])  # no longer counted

    def test_undo_never_overwrites_another_file(self):
        first, _ = self.load_folder()
        self.save(first["id"], "2/23/26")
        (self.folder / "scan1.pdf").write_bytes(b"%PDF-1.4 another file")
        resp = self.call("post", f"/api/items/{first['id']}/undo")
        self.assertEqual(resp.json["file"], "scan1 (2).pdf")
        self.assertEqual((self.folder / "scan1.pdf").read_bytes(), b"%PDF-1.4 another file")

    def test_old_log_lines_still_count(self):
        self.log.write_text(
            '{"saved_at": "2026-11-30T10:00:00", "route": "quick", "reasons": [], "edited": []}\n'
            '{"saved_at": "2026-11-30T10:01:00", "route": "quick", "reasons": [], "edited": []}\n')
        self.assertEqual(len(report.load_reviews()), 2)

    def test_stats_page_and_history(self):
        rows = [
            {"saved_at": "2026-11-23T09:00:00", "route": "quick", "reasons": [], "edited": [],
             "input_tokens": 1000, "output_tokens": 100},
            {"saved_at": "2026-11-30T09:00:00", "route": "careful", "reasons": ["dates_unsure"],
             "edited": ["dates"], "input_tokens": 1000, "output_tokens": 100},
            {"saved_at": "2026-11-30T10:00:00", "route": "quick", "reasons": [], "edited": ["name"],
             "input_tokens": 1000, "output_tokens": 100},
        ]
        jobs = report.metrics(rows)["jobs"]
        self.assertEqual([j["date"] for j in jobs], ["2026-11-23", "2026-11-30"])
        self.assertEqual([j["reviewed"] for j in jobs], [1, 2])
        self.assertEqual(jobs[1]["lanes"]["quick"]["fixed"], 1)

        self.assertEqual(self.client.get("/stats", **HOST).status_code, 200)
        data = self.client.get("/metrics.json", **HOST).json
        self.assertEqual(data["totals"]["reviewed"], 0)
        self.assertEqual(self.client.get("/stats", base_url="http://evil.example:8765").status_code, 403)

    def wait_ready(self):
        for _ in range(100):
            items = self.call("get", "/api/items").json
            if all(i["status"] == "ready" for i in items):
                return items
            time.sleep(0.01)
        self.fail("labelling never finished")

    def test_folder_skips_files_already_named(self):
        (self.folder / "Alma Testperson_PCS_2-23-26.pdf").write_bytes(b"%PDF-1.4 done")
        (self.folder / "Alma Testperson_PCS_2-24-26 (2).pdf").write_bytes(b"%PDF-1.4 done")
        resp = self.call("post", "/api/folder", {"folder": str(self.folder), "skip_named": True}).json
        self.assertEqual((resp["added"], resp["skipped_named"]), (2, 2))
        self.assertEqual(sorted(i["file"] for i in self.wait_ready()), ["scan1.pdf", "scan2.pdf"])
        # Unticked, the named files are added too.
        resp = self.call("post", "/api/folder", {"folder": str(self.folder), "skip_named": False}).json
        self.assertEqual((resp["added"], resp["already_listed"]), (2, 2))

    def test_usb_companion_files_are_left_out(self):
        # What a Mac writes next to each file on a FAT32 USB drive: same name, "._" in front.
        (self.folder / "._scan1.pdf").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 60)
        (self.folder / "broken.pdf").write_bytes(b"not a pdf")
        resp = self.call("post", "/api/folder", {"folder": str(self.folder)}).json
        self.assertEqual((resp["added"], resp["not_pdf"]), (2, 1))
        self.assertEqual(sorted(i["file"] for i in self.wait_ready()), ["scan1.pdf", "scan2.pdf"])
        bad = self.call("post", "/api/folder", {"folder": str(self.folder / "._scan1.pdf")})
        self.assertEqual(bad.status_code, 400)

    def test_paste_a_single_pdf_path(self):
        pasted = f"'{self.folder / 'scan2.pdf'}'"  # Finder's "Copy as Pathname" can add quotes
        resp = self.call("post", "/api/folder", {"folder": pasted}).json
        self.assertEqual(resp["added"], 1)
        self.assertEqual([i["file"] for i in self.wait_ready()], ["scan2.pdf"])
        bad = self.call("post", "/api/folder", {"folder": str(self.folder / "notes.txt")})
        self.assertEqual(bad.status_code, 400)

    def test_choose_folder_and_files(self):
        import web
        with patch.object(web, "pick", return_value=[self.folder / "scan1.pdf",
                                                      self.folder / "notes.txt"]):
            resp = self.call("post", "/api/pick", {"kind": "files"}).json
        self.assertEqual((resp["added"], resp["not_pdf"]), (1, 1))
        with patch.object(web, "pick", return_value=[self.folder]):
            resp = self.call("post", "/api/pick", {"kind": "folder"}).json
        self.assertEqual((resp["added"], resp["already_listed"]), (1, 1))
        with patch.object(web, "pick", return_value=None):
            self.assertEqual(self.call("post", "/api/pick", {"kind": "files"}).json,
                             {"cancelled": True})
        self.assertEqual(self.call("post", "/api/pick", {"kind": "rm"}).status_code, 400)

    def test_review_time_uses_active_seconds_and_is_capped(self):
        first, _ = self.load_folder()
        self.call("get", f"/api/items/{first['id']}")
        self.call("post", f"/api/items/{first['id']}/save",
                  {"name": "A B", "type": "PCS", "dates": "2/23/26", "active_seconds": 12.5})
        self.assertEqual(report.load_reviews()[0]["review_seconds"], 12.5)
        long_break = {"saved_at": "2026-12-14T09:00:00", "route": "careful", "reasons": [],
                      "edited": [], "review_seconds": 5000}
        self.assertEqual(report.summarize([long_break])["lanes"]["careful"]["review_seconds"],
                         report.MAX_FILE_SECONDS)

    def test_save_can_add_a_new_name_to_the_list(self):
        first, second = self.load_folder()
        status = self.call("post", "/api/list-status", {"name": "dana newperson", "type": "PCS"}).json
        self.assertEqual(status, {"list": "client", "on_list": False, "close_to": ""})

        resp = self.call("post", f"/api/items/{first['id']}/save",
                         {"name": "dana newperson", "type": "PCS", "dates": "2/23/26",
                          "add_to_list": True})
        self.assertEqual(resp.json["added_to_list"], "client")
        self.assertEqual(self.clients.read_text().splitlines()[-1], "Dana Newperson")
        self.assertTrue(json.loads(self.log.read_text().splitlines()[-1])["added_to_list"])
        self.assertNotIn("Dana", self.log.read_text())  # the log still holds no names

        # Saving the same name again doesn't add it twice.
        self.call("post", f"/api/items/{second['id']}/save",
                  {"name": "Dana Newperson", "type": "PCS", "dates": "2/24/26", "add_to_list": True})
        self.assertEqual(self.clients.read_text().count("Dana Newperson"), 1)

        # Undo on the first file takes the name back off.
        self.call("post", f"/api/items/{first['id']}/undo")
        self.assertNotIn("Dana Newperson", self.clients.read_text())

    def test_names_go_to_the_right_list_or_not_at_all(self):
        first, second = self.load_folder()
        self.call("post", f"/api/items/{first['id']}/save",
                  {"name": "Eli Staff", "type": "TS", "dates": "2/23/26", "add_to_list": True})
        self.assertIn("Eli Staff", self.employees.read_text())
        self.assertNotIn("Eli Staff", self.clients.read_text())

        # A close spelling of someone on the list isn't added as a near-duplicate.
        status = self.call("post", "/api/list-status", {"name": "Alma Testpersen", "type": "PCS"}).json
        self.assertEqual(status["close_to"], "Alma Testperson")
        resp = self.call("post", f"/api/items/{second['id']}/save",
                         {"name": "Alma Testpersen", "type": "PCS", "dates": "2/23/26",
                          "add_to_list": True})
        self.assertEqual(resp.json["added_to_list"], "")
        self.assertNotIn("Testpersen", self.clients.read_text())

    def test_names_are_not_added_unless_asked(self):
        first, _ = self.load_folder()
        self.call("post", f"/api/items/{first['id']}/save",
                  {"name": "Fay Other", "type": "PCS", "dates": "2/23/26"})
        self.assertNotIn("Fay Other", self.clients.read_text())

    def test_incomplete_fields_are_refused(self):
        item = self.load_folder()[0]
        for body in ({"name": "", "type": "PCS", "dates": "2/23/26"},
                     {"name": "A B", "type": "XX", "dates": "2/23/26"},
                     {"name": "A B", "type": "PCS", "dates": "soon"}):
            resp = self.call("post", f"/api/items/{item['id']}/save", body)
            self.assertEqual(resp.status_code, 400, body)
        self.assertTrue((self.folder / item["file"]).exists())

    def test_preview(self):
        resp = self.call("post", "/api/preview",
                         {"name": "a b", "type": "TS", "dates": "12/30/25, 1/2/26"})
        self.assertEqual(resp.json["filename"], "A B_TS_12-30-25_1-2-26.pdf")
        resp = self.call("post", "/api/preview", {"name": "a b", "type": "TS", "dates": ""})
        self.assertEqual(resp.json["filename"], "")

    def test_date_field_matches_the_desktop_app(self):
        self.assertEqual([d.isoformat() for d in parse_dates_field("2/24/26, 2-23-2026 2/24/26")],
                         ["2026-02-23", "2026-02-24"])


if __name__ == "__main__":
    unittest.main()
