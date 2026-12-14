"""Testes do sincronizador sem tráfego de rede ou documentos jurídicos reais."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import connect
from sync_sources import load_catalog, sync_catalog


class SyncTests(unittest.TestCase):
    def test_catalog_rejects_unapproved_and_duplicate_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            catalog = Path(temp) / "catalog.json"
            catalog.write_text(json.dumps({"sources": [{
                "id": "unapproved", "tribunal": "TRT-23", "edition": "01/2026",
                "url": "https://pje.trt23.jus.br/jurisprudencia/test.pdf"
            }]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "TJMT"):
                load_catalog(catalog)
            source = {
                "id": "repeat", "tribunal": "TJMT", "edition": "35/2026",
                "url": "https://cms-midia.tjmt.jus.br/files/public.pdf"}
            catalog.write_text(json.dumps({"sources": [source, source]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicado"):
                load_catalog(catalog)

    def test_import_once_and_keep_provenance(self):
        with tempfile.TemporaryDirectory() as temp:
            conn = connect(Path(temp) / "test.sqlite")
            source = {
                "id": "test-tjmt", "tribunal": "TJMT", "edition": "35/2026",
                "url": "https://cms-midia.tjmt.jus.br/test.pdf"}
            with patch("sync_sources.download_pdf", return_value=b"%PDF-synthetic-test") as down, \
                 patch("sync_sources.import_pdf", return_value={"found": 2, "inserted": 2, "duplicates": 0}) as ingest:
                first = sync_catalog(conn, [source], session=object())
                second = sync_catalog(conn, [source], session=object())
            self.assertEqual(first[0]["status"], "imported")
            self.assertEqual(first[0]["inserted"], 2)
            self.assertEqual(second[0]["status"], "unchanged")
            down.assert_called_once()
            ingest.assert_called_once()
            stored = conn.execute("SELECT url,sha256,status FROM sync_sources").fetchone()
            self.assertEqual(stored["url"], source["url"])
            self.assertTrue(stored["sha256"])
            conn.close()

    def test_failed_download_is_recorded_and_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            conn = connect(Path(temp) / "test.sqlite")
            source = {
                "id": "test-tjmt", "tribunal": "TJMT", "edition": "35/2026",
                "url": "https://cms-midia.tjmt.jus.br/test.pdf"}
            with patch("sync_sources.download_pdf", side_effect=ValueError("Indisponível")):
                result = sync_catalog(conn, [source], session=object())
            self.assertEqual(result[0]["status"], "error")
            with patch("sync_sources.download_pdf", return_value=b"%PDF-test"), \
                 patch("sync_sources.import_pdf", return_value={"found": 1, "inserted": 1, "duplicates": 0}):
                retry = sync_catalog(conn, [source], session=object())
            self.assertEqual(retry[0]["status"], "imported")
            conn.close()

    def test_dry_run_does_not_download(self):
        with tempfile.TemporaryDirectory() as temp:
            conn = connect(Path(temp) / "test.sqlite")
            source = {"id": "test-tjmt", "tribunal": "TJMT", "edition": "35/2026",
                      "url": "https://cms-midia.tjmt.jus.br/test.pdf"}
            with patch("sync_sources.download_pdf") as down:
                result = sync_catalog(conn, [source], dry_run=True, session=object())
            self.assertEqual(result[0]["status"], "preview")
            down.assert_not_called()
            conn.close()


if __name__ == "__main__":
    unittest.main()
