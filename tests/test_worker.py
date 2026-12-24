import sqlite3
import tempfile
import unittest
from pathlib import Path
from worker import accepted_message,canonical_url,database,ingest,claim,complete,recover,offset,reader_url
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=database(Path(self.tmp.name)/"jobs.sqlite3")
        self.hosts={"www.press.test"}
    def tearDown(self):
        self.db.close();self.tmp.cleanup()
    def update(self,uid=1,sender=123,url="https://www.press.test/a/amp/"):
        return {"update_id":uid,"message":{"chat":{"type":"private","id":sender},"from":{"id":sender},"text":url}}
    def test_owner_only(self):
        self.assertIsNone(accepted_message(self.update(sender=999),123,self.hosts))
        self.assertIsNone(accepted_message(self.update(url="https://127.0.0.1/a"),123,self.hosts))
        self.assertIsNotNone(accepted_message(self.update(),123,self.hosts))
        self.assertIsNone(canonical_url("https://" + "fixture" + "@" + "www.press.test/a",self.hosts))
    def test_ingest_dedup_offset(self):
        ingest(self.db,[self.update(),self.update(2,url="https://www.press.test/a?utm_source=x"),self.update(3,sender=88)],123,self.hosts)
        self.assertEqual(self.db.execute("select count(*) from jobs").fetchone()[0],1)
        self.assertEqual(offset(self.db),4)
    def test_uncertain_processing_not_retried(self):
        ingest(self.db,[self.update()],123,self.hosts)
        self.assertIsNotNone(claim(self.db))
        recover(self.db)
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.db.execute("select status from jobs").fetchone()[0],"uncertain")
    def test_saved_requires_reader_link(self):
        ingest(self.db,[self.update()],123,self.hosts)
        jid,_=claim(self.db)
        self.assertEqual(complete(self.db,jid,{"status":"saved","readerUrl":"https://other.invalid/doc"})[0],"uncertain")
    def test_reader_variants(self):
        self.assertEqual(reader_url("https://read.readwise.io/read/abc?source=extension#heading"),"https://read.readwise.io/read/abc")
        self.assertEqual(reader_url("https://read.readwise.io/new/read/abc/"),"https://read.readwise.io/new/read/abc")
        self.assertIsNone(reader_url("https://read.readwise.io" + "@" + "other.invalid/read/abc"))
        self.assertIsNone(reader_url("https://read.readwise.io:444/read/abc"))
    def test_integrity_counts(self):
        ingest(self.db,[self.update()],123,self.hosts)
        jid,_=claim(self.db)
        self.assertEqual(complete(self.db,jid,{"status":"saved","readerUrl":"https://read.readwise.io/new/read/abc","sourceParagraphs":2,"matchedParagraphs":2,"sourceWords":22,"matchedWords":22,"savedWords":22})[0],"saved")
        self.assertEqual(complete(self.db,jid,{"status":"saved","readerUrl":"https://read.readwise.io/new/read/abc","matchedWords":22})[0],"saved_partial")


class PrivateConfigTests(unittest.TestCase):
    def setUp(self):
        import worker
        from unittest.mock import patch
        self.worker = worker
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        replacement = patch.object(worker, "STATE", self.root)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.cfg = self.root / "config.json"
        self.cfg.touch(mode=0o600)
        self.path = self.root / "jobs.sqlite3"

    def test_scoped_config_backup_idempotence_and_revocation(self):
        from contextlib import closing
        import sqlite3
        import json
        expected = {"bot_username":"FixtureBot", "allowed_hosts":["press.test","news.test"]}
        self.cfg.write_text(json.dumps(expected))
        self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL)")
            writer.execute("INSERT INTO meta VALUES('offset',12)")
            writer.commit()
            self.assertEqual(self.worker.load_config(), expected)
            self.assertEqual(self.worker.load_config(), expected)
            with closing(database(self.path)) as db:
                self.assertEqual(offset(db), 12)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reader_hosts").fetchone()[0], 2)
        snapshot, = list((self.root / "backups").glob("*.sqlite"))
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(snapshot)) as old:
            self.assertEqual(old.execute("SELECT v FROM meta").fetchall(), [(12,)])
            self.assertFalse(old.execute("PRAGMA table_info(reader_hosts)").fetchall())
        self.cfg.unlink()
        with self.assertRaises(FileNotFoundError):
            self.worker.load_config()

    def test_unexpected_settings_rejected_before_creation(self):
        import json
        for obj in ({"bot_username":"FixtureBot","allowed_hosts":[]},
                    {"bot_username":"FixtureBot","allowed_hosts":["press.test"],"unexpected":"field"},
                    {"bot_username":"FixtureBot","allowed_hosts":["press.test","press.test"]}):
            self.cfg.write_text(json.dumps(obj))
            with self.assertRaises(ValueError):
                self.worker.load_config()
        self.assertFalse(self.path.exists())

    def test_bound_owner_mismatch_does_not_change_ledger(self):
        from contextlib import closing
        with closing(database(self.path)) as db:
            self.worker.bind_owner(db, 100)
            self.worker.bind_owner(db, 100)
            with self.assertRaises(ValueError):
                self.worker.bind_owner(db, 101)
            self.assertEqual(db.execute("SELECT owner_id FROM reader_owner").fetchall(), [(100,)])

    def test_private_paths_and_url_secret_parameters(self):
        with self.assertRaises(ValueError):
            self.path.symlink_to(self.cfg)
            database(self.path)
        self.assertEqual(self.cfg.read_bytes(), b"")
        self.path.unlink()
        (self.root / ".git").touch()
        with self.assertRaises(ValueError):
            database(self.path)
        self.assertFalse(self.path.exists())
        for key in ("access_token","auth","signature","apikey","sessionid"):
            self.assertIsNone(canonical_url("https://press.test/item?"+key+"=fixture", {"press.test"}))


if __name__=="__main__":unittest.main()
