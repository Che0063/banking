import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


def load_app(db_path):
    source = Path("backend/main.py").read_text().replace(
        'DB_PATH = "/data/banking.db"', f"DB_PATH = {db_path!r}"
    )
    module = types.ModuleType("tested_main")
    exec(compile(source, "backend/main.py", "exec"), module.__dict__)
    module.APP_PASSWORD = "pw"
    module._valid_tokens.clear()
    return module


class ApiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.main = load_app(os.path.join(self.tmp.name, "banking.db"))
        self.client = TestClient(self.main.app)
        login = self.client.post("/api/auth/login", json={"password": "pw"})
        self.assertEqual(login.status_code, 200, login.text)
        self.headers = {"Authorization": f"Bearer {login.json()['token']}"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_transaction_after_audit_uses_tx_id(self):
        # Creating a second row after an audited first create must not confuse last_insert_rowid.
        a = self.client.post("/api/transactions", headers=self.headers, json={
            "date": "2026-03-01", "value_date": None, "amount": -1, "merchant": "A",
            "category": "Food", "notes": None, "person1_pct": 0.5, "is_transfer": False,
            "is_starting_balance": False,
        })
        self.assertEqual(a.status_code, 200, a.text)
        b = self.client.post("/api/transactions", headers=self.headers, json={
            "date": "2026-03-02", "value_date": None, "amount": -2, "merchant": "B",
            "category": "Food", "notes": None, "person1_pct": None, "is_transfer": False,
            "is_starting_balance": False,
        })
        self.assertEqual(b.status_code, 200, b.text)
        body = b.json()
        self.assertEqual(body["merchant"], "B")
        self.assertTrue(body["is_pending"])
        self.assertNotEqual(body["id"], a.json()["id"])

    def test_version_endpoint_no_auth(self):
        os.environ["BUILD_DATE"] = "2026-08-25T12:00:00Z"
        os.environ["GIT_SHA"] = "abcdef1"
        os.environ["GIT_REF"] = "cursor/test"
        try:
            res = self.client.get("/api/version")
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertEqual(body["built_at"], "2026-08-25T12:00:00Z")
            self.assertEqual(body["git_sha"], "abcdef1")
            self.assertEqual(body["git_ref"], "cursor/test")
        finally:
            for key in ("BUILD_DATE", "GIT_SHA", "GIT_REF"):
                os.environ.pop(key, None)

    def test_import_history_audit_exports_and_restore(self):
        self.assertEqual(self.client.get("/api/backup?token=bad").status_code, 401)
        self.assertEqual(self.client.get("/api/backup", headers=self.headers).status_code, 200)

        transfer = self.client.post("/api/transactions", headers=self.headers, json={
            "date": "2026-01-01", "value_date": "2026-01-02", "amount": -100,
            "merchant": "Transfer demo", "category": "Transfer", "notes": None,
            "person1_pct": 0.25, "is_transfer": True, "is_starting_balance": False,
        })
        self.assertEqual(transfer.status_code, 200, transfer.text)
        self.assertEqual(transfer.json()["person1_amount"], -25)

        csv_export = self.client.get("/api/export/csv?categories=Transfer", headers=self.headers)
        self.assertEqual(csv_export.status_code, 200, csv_export.text)
        self.assertIn("Transfer demo", csv_export.text)

        confirm = self.client.post("/api/import/confirm", headers=self.headers, json={"rows": [
            {"date": "2026-02-01", "value_date": "2026-02-05", "amount": -5, "merchant": "Later",
             "category": "Food", "notes": None, "person1_pct": 0.5, "person2_pct": 0.5,
             "is_transfer": 0, "action": "import", "_source": "test"},
            {"date": "2026-02-02", "value_date": "2026-02-03", "amount": -6, "merchant": "Earlier",
             "category": "Food", "notes": None, "person1_pct": 0.5, "person2_pct": 0.5,
             "is_transfer": 0, "action": "import", "_source": "test"},
        ]})
        self.assertEqual(confirm.status_code, 200, confirm.text)
        session = self.client.get("/api/import/sessions", headers=self.headers).json()[0]
        rows = self.client.get(f"/api/import/sessions/{session['id']}/transactions", headers=self.headers).json()
        self.assertEqual([r["merchant"] for r in rows], ["Earlier", "Later"])

        remove = self.client.delete(
            f"/api/import/sessions/{session['id']}/transactions/{rows[0]['id']}",
            headers=self.headers,
        )
        self.assertEqual(remove.status_code, 200, remove.text)
        self.assertEqual(remove.json()["remaining"], 1)

        preset = self.client.post("/api/import/presets", headers=self.headers, json={
            "name": "CommBank monthly", "source": "commbank", "notes": "Monthly CSV",
        })
        self.assertEqual(preset.status_code, 200, preset.text)
        self.assertEqual(self.client.get("/api/import/presets", headers=self.headers).json()[0]["source"], "commbank")

        old_db = os.path.join(self.tmp.name, "old.db")
        conn = sqlite3.connect(old_db)
        conn.executescript("""
        CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT,date TEXT NOT NULL,amount REAL NOT NULL,merchant TEXT NOT NULL,category TEXT NOT NULL,notes TEXT,person1_pct REAL,person2_pct REAL,is_transfer INTEGER DEFAULT 0,created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE categories (id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT UNIQUE NOT NULL,is_default INTEGER DEFAULT 0);
        CREATE TABLE rules (id INTEGER PRIMARY KEY AUTOINCREMENT,pattern TEXT NOT NULL,category TEXT NOT NULL,use_regex INTEGER DEFAULT 0,created_at TEXT DEFAULT (datetime('now')));
        CREATE TABLE settings (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE import_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT,imported_at TEXT DEFAULT (datetime('now')),source TEXT,count INTEGER);
        CREATE TABLE import_session_ids (session_id INTEGER,transaction_id INTEGER);
        """)
        conn.commit(); conn.close()
        with open(old_db, "rb") as backup:
            restore = self.client.post(
                "/api/restore", headers=self.headers,
                files={"file": ("old.db", backup, "application/octet-stream")},
            )
        self.assertEqual(restore.status_code, 200, restore.text)
        conn = sqlite3.connect(self.main.DB_PATH)
        tx_cols = {row[1] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()}
        audit_rows = conn.execute("SELECT action FROM audit_logs").fetchall()
        conn.close()
        self.assertIn("value_date", tx_cols)
        self.assertTrue(any(row[0] == "restore" for row in audit_rows))

    def test_commbank_csv_headed_and_legacy_formats(self):
        headed = (
            '"Transaction Date","Description","Amount","Balance"\n'
            '"21/12/2026","Breadtop (Parkmore)","-4.4","8678.61"\n'
            '"20/12/2026","Fast Transfer from Anthony Chen Income Income","1500","9986.01"\n'
        ).encode()
        parse_new = self.client.post(
            "/api/import/commbank/parse",
            headers=self.headers,
            files={"file": ("headed.csv", headed, "text/csv")},
        )
        self.assertEqual(parse_new.status_code, 200, parse_new.text)
        body = parse_new.json()
        self.assertEqual(body["skipped"], 0)
        self.assertEqual(len(body["rows"]), 2)
        self.assertEqual(body["rows"][0]["date"], "2026-12-21")
        self.assertEqual(body["rows"][0]["amount"], -4.4)
        self.assertEqual(body["rows"][0]["merchant"], "Breadtop (Parkmore)")
        self.assertEqual(body["rows"][1]["amount"], 1500.0)

        legacy = b"21/12/2026,-4.40,Breadtop (Parkmore),8678.61\n"
        parse_old = self.client.post(
            "/api/import/commbank/parse",
            headers=self.headers,
            files={"file": ("legacy.csv", legacy, "text/csv")},
        )
        self.assertEqual(parse_old.status_code, 200, parse_old.text)
        old_body = parse_old.json()
        self.assertEqual(old_body["skipped"], 0)
        self.assertEqual(len(old_body["rows"]), 1)
        self.assertEqual(old_body["rows"][0]["amount"], -4.4)

        created = self.client.post("/api/transactions", headers=self.headers, json={
            "date": "2026-12-20", "value_date": "2026-12-21", "amount": -4.4,
            "merchant": "Breadtop (Parkmore)", "category": "Food", "notes": None,
            "person1_pct": 0.5, "is_transfer": False, "is_starting_balance": False,
        })
        self.assertEqual(created.status_code, 200, created.text)
        attach = self.client.post(
            "/api/import/attach-statement-dates",
            headers=self.headers,
            files={"file": ("headed.csv", headed, "text/csv")},
        )
        self.assertEqual(attach.status_code, 200, attach.text)
        self.assertGreaterEqual(attach.json()["updated"], 1)

    def test_categories_sorted_and_keyword_false_positives(self):
        cats = self.client.get("/api/categories", headers=self.headers).json()
        self.assertEqual(cats, sorted(cats, key=lambda s: s.lower()))

        headed = (
            '"Transaction Date","Description","Amount","Balance"\n'
            '"20/12/2026","Transfer to Anthony Ubank CommBank app Maldives Accommodation","-293","8683.01"\n'
            '"19/12/2026","Transfer to Vinisha Madhuwanthi CommBank app Sri Lanka Tour","-1510","6996.27"\n'
            '"19/12/2026","Transfer from xx6717 CommBank app Sri Lanka Tour","1510","8506.27"\n'
            '"20/12/2026","Daniel\'s Donuts (Parkmore Shopping Centre)","-4.9","8486.01"\n'
            '"19/12/2026","Rozzi\'s Italian Canteen (Chadstone)","-5.36","6990.91"\n'
            '"17/12/2026","Cinnamon Gate (Noble Park)","-19.5","7006.27"\n'
            '"16/12/2026","New Lanka Restaurant","-7.5","5041.77"\n'
        ).encode()
        parsed = self.client.post(
            "/api/import/commbank/parse",
            headers=self.headers,
            files={"file": ("cats.csv", headed, "text/csv")},
        )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        by_merchant = {r["merchant"]: r["category"] for r in parsed.json()["rows"]}
        self.assertEqual(by_merchant["Transfer to Anthony Ubank CommBank app Maldives Accommodation"], "Transfer")
        self.assertEqual(by_merchant["Transfer to Vinisha Madhuwanthi CommBank app Sri Lanka Tour"], "Transfer")
        self.assertEqual(by_merchant["Transfer from xx6717 CommBank app Sri Lanka Tour"], "Income")
        self.assertEqual(by_merchant["Daniel's Donuts (Parkmore Shopping Centre)"], "Food")
        self.assertEqual(by_merchant["Rozzi's Italian Canteen (Chadstone)"], "Food")
        self.assertEqual(by_merchant["Cinnamon Gate (Noble Park)"], "Unassigned")
        self.assertEqual(by_merchant["New Lanka Restaurant"], "Food")

        created = self.client.post("/api/transactions", headers=self.headers, json={
            "date": "2026-12-17", "value_date": "2026-12-17", "amount": -19.5,
            "merchant": "Cinnamon Gate (Noble Park)", "category": "Unassigned", "notes": None,
            "person1_pct": 0.5, "is_transfer": False, "is_starting_balance": False,
        })
        self.assertEqual(created.status_code, 200, created.text)
        rule = self.client.post("/api/rules", headers=self.headers, json={
            "pattern": "Cinnamon Gate", "category": "Food", "use_regex": False, "apply_existing": True,
        })
        self.assertEqual(rule.status_code, 200, rule.text)
        self.assertGreaterEqual(rule.json()["updated"], 1)
        txs = self.client.get("/api/transactions", headers=self.headers).json()["transactions"]
        cinnamon = [t for t in txs if "Cinnamon Gate" in t["merchant"]]
        self.assertTrue(cinnamon)
        self.assertTrue(all(t["category"] == "Food" for t in cinnamon))

        again = self.client.post(
            "/api/import/commbank/parse",
            headers=self.headers,
            files={"file": ("cats.csv", headed, "text/csv")},
        )
        cinnamon_row = [r for r in again.json()["rows"] if "Cinnamon Gate" in r["merchant"]][0]
        self.assertEqual(cinnamon_row["category"], "Food")


if __name__ == "__main__":
    unittest.main()
