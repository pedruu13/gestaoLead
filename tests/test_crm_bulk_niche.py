import os
import sqlite3
import tempfile
import unittest

import app as gestao_app


class TestCrmBulkNicheAction(unittest.TestCase):
    def setUp(self):
        self.fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.original_db = gestao_app.DB_NAME
        gestao_app.DB_NAME = self.db_path
        gestao_app.init_db()
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO leads (place_id, nome, nicho, status) VALUES (?, ?, ?, ?)",
            [
                ("p1", "Clinica A", "Odontologia", "Novo"),
                ("p2", "Clinica B", "odontologia", "Novo"),
                ("p3", "Clinica C", "Odontologia", "Contatado"),
                ("p4", "Estetica D", "Clínica de Estética", "Novo"),
            ],
        )
        conn.commit()
        conn.close()
        gestao_app.app.config["TESTING"] = True
        self.client = gestao_app.app.test_client()
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user"] = "Admin"

    def tearDown(self):
        gestao_app.DB_NAME = self.original_db
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_bulk_niche_discard_and_delete_only_inbox(self):
        res_discard = self.client.post(
            "/api/leads/bulk-niche-action",
            json={"niche": "Odontologia", "action": "discard", "crm_view": "inbox"},
        )
        self.assertEqual(res_discard.status_code, 200)
        data_discard = res_discard.get_json()
        self.assertTrue(data_discard["success"])
        self.assertEqual(data_discard["affected"], 2)

        conn = sqlite3.connect(self.db_path)
        rows = dict(conn.execute("SELECT place_id, status FROM leads").fetchall())
        conn.close()
        self.assertEqual(rows["p1"], "Descartado")
        self.assertEqual(rows["p2"], "Descartado")
        self.assertEqual(rows["p3"], "Contatado")
        self.assertEqual(rows["p4"], "Novo")

        res_delete = self.client.post(
            "/api/leads/bulk-niche-action",
            json={"niche": "Clínica de Estética", "action": "delete", "crm_view": "inbox"},
        )
        self.assertEqual(res_delete.status_code, 200)
        self.assertEqual(res_delete.get_json()["affected"], 1)

        conn = sqlite3.connect(self.db_path)
        remaining = {row[0] for row in conn.execute("SELECT place_id FROM leads").fetchall()}
        conn.close()
        self.assertNotIn("p4", remaining)
        self.assertEqual(remaining, {"p1", "p2", "p3"})


if __name__ == "__main__":
    unittest.main()
