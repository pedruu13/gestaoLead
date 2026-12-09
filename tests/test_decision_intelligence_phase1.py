import os
import sqlite3
import tempfile
import unittest

import app as gestao_app
from decision_intelligence_schema import (
    add_evidence,
    cache_lookup,
    cache_store,
    enqueue_enrichment_job,
    fail_enrichment_job,
    init_decision_intelligence_schema,
    recover_interrupted_jobs,
    save_job_checkpoint,
    source_quota_available,
    update_lead_company_profile,
    upsert_decision_maker,
    upsert_professional_contact,
)


class TestDecisionIntelligencePhase1(unittest.TestCase):
    def setUp(self):
        self.fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.original_db = gestao_app.DB_NAME
        gestao_app.DB_NAME = self.db_path
        gestao_app.app.config["TESTING"] = True
        gestao_app.init_db()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """INSERT INTO leads (place_id, nome, nicho, bairro, telefone, potencial, status, do_not_contact)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("p_legacy", "Empresa Legada LTDA", "Odontologia", "Moema - SP", "(11) 98888-7777", 82, "Novo", 0),
        )
        conn.execute(
            """INSERT INTO leads (place_id, nome, nicho, status, do_not_contact)
               VALUES (?, ?, ?, ?, ?)""",
            ("p_dnc", "Empresa Bloqueada", "Estética", "Novo", 1),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        gestao_app.DB_NAME = self.original_db
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_idempotent_migration_preserves_existing_leads_and_adds_company_fields(self):
        conn = sqlite3.connect(self.db_path)
        init_decision_intelligence_schema(conn)
        init_decision_intelligence_schema(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
        for col in ("cnpj", "razao_social", "porte", "decisores_status"):
            self.assertIn(col, cols)
        legacy = conn.execute("SELECT nome, potencial FROM leads WHERE place_id = 'p_legacy'").fetchone()
        conn.close()
        self.assertEqual(legacy[0], "Empresa Legada LTDA")
        self.assertEqual(legacy[1], 82)

        updated = update_lead_company_profile(
            self.db_path, "p_legacy", cnpj="12.345.678/0001-99",
            razao_social="EMPRESA LEGADA SERVICOS LTDA", porte="ME", decisores_status="ready",
        )
        self.assertTrue(updated)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT cnpj, razao_social, porte, potencial FROM leads WHERE place_id = 'p_legacy'").fetchone()
        conn.close()
        self.assertEqual(row[0], "12345678000199")
        self.assertEqual(row[1], "EMPRESA LEGADA SERVICOS LTDA")
        self.assertEqual(row[2], "ME")
        self.assertEqual(row[3], 82)

    def test_multiple_decision_makers_contacts_evidence_and_separate_confidences(self):
        dm1 = upsert_decision_maker(
            self.db_path, "p_legacy", "Carlos Mendes",
            role_title="Sócio-Administrador", role_category="socio", has_role_evidence=True,
            is_primary=True, identity_confidence=90, company_link_confidence=85,
            validation_status="CONFIRMADO", linkedin_url="https://www.linkedin.com/in/carlos-mendes-sp",
        )
        dm2 = upsert_decision_maker(
            self.db_path, "p_legacy", "Ana Paula Costa",
            role_title="Diretora", role_category="diretor", has_role_evidence=True,
            identity_confidence=70, company_link_confidence=65,
            email="ana@empresalegada.com.br",
        )
        self.assertNotEqual(dm1, dm2)

        c1 = upsert_professional_contact(
            self.db_path, "p_legacy", "email", "carlos@empresalegada.com.br",
            decision_maker_id=dm1, contact_role="decisor", has_role_evidence=True, contact_confidence=88,
        )
        c2 = upsert_professional_contact(
            self.db_path, "p_legacy", "whatsapp", "(11) 98888-7777",
            decision_maker_id=dm1, contact_role="recepcao", has_role_evidence=False, contact_confidence=40,
        )
        ev1 = add_evidence(
            self.db_path, "p_legacy", source="cnpj_qsa", evidence_type="vinculo_empresarial",
            source_priority=2, source_url="https://brasilapi.com.br/api/cnpj/v1/12345678000199",
            raw_excerpt="Carlos Mendes - Sócio-Administrador", confidence_delta=35,
            decision_maker_id=dm1, contact_id=c1,
        )
        self.assertGreater(ev1, 0)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        dm1_row = conn.execute("SELECT * FROM decision_makers WHERE id = ?", (dm1,)).fetchone()
        c2_row = conn.execute("SELECT * FROM decision_maker_contacts WHERE id = ?", (c2,)).fetchone()
        ev_count = conn.execute("SELECT COUNT(*) FROM decision_maker_evidence WHERE place_id = 'p_legacy'").fetchone()[0]
        conn.close()

        self.assertEqual(dm1_row["identity_confidence"], 90)
        self.assertEqual(dm1_row["company_link_confidence"], 85)
        self.assertEqual(c2_row["contact_confidence"], 40)
        # Sem evidência explícita de recepção, não classifica como recepção
        self.assertEqual(c2_row["contact_role"], "nao_classificado")
        self.assertEqual(ev_count, 1)

    def test_role_guard_and_homonym_dedup_protection(self):
        # Não classifica como proprietário/recepção/contabilidade sem evidência
        dm_unverified = upsert_decision_maker(
            self.db_path, "p_legacy", "João Silva",
            role_category="proprietario", has_role_evidence=False,
        )
        # Outro homônimo "João Silva" sem chave forte NÃO pode fundir automaticamente
        dm_homonym = upsert_decision_maker(
            self.db_path, "p_legacy", "João Silva",
            role_category="contabilidade", has_role_evidence=False,
        )
        self.assertNotEqual(dm_unverified, dm_homonym)

        # Mesmo decisor com mesma chave forte (LinkedIn) DEVE deduplicar
        dm_li_1 = upsert_decision_maker(
            self.db_path, "p_legacy", "Mariana Souza",
            linkedin_url="https://linkedin.com/in/mariana-souza-123/", identity_confidence=60,
        )
        dm_li_2 = upsert_decision_maker(
            self.db_path, "p_legacy", "Mariana Souza",
            linkedin_url="https://www.linkedin.com/in/mariana-souza-123",
            role_category="proprietario", has_role_evidence=True, identity_confidence=95,
        )
        self.assertEqual(dm_li_1, dm_li_2)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM decision_makers WHERE id IN (?, ?, ?)", (dm_unverified, dm_homonym, dm_li_1)).fetchall()
        conn.close()
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id[dm_unverified]["role_category"], "nao_classificado")
        self.assertEqual(by_id[dm_homonym]["role_category"], "nao_classificado")
        self.assertEqual(by_id[dm_homonym]["possible_duplicate_of"], dm_unverified)
        self.assertEqual(by_id[dm_li_1]["role_category"], "proprietario")
        self.assertEqual(by_id[dm_li_1]["identity_confidence"], 95)

    def test_enrichment_jobs_checkpoint_retry_recovery_dnc_and_cache(self):
        # Respeita do_not_contact
        dnc_job = enqueue_enrichment_job(self.db_path, "p_dnc")
        self.assertEqual(dnc_job["status"], "blocked_dnc")

        # Job normal com checkpoint, falha/retry e recuperação após restart
        job = enqueue_enrichment_job(self.db_path, "p_legacy", max_attempts=3)
        self.assertEqual(job["status"], "pending")
        # Evita duplicidade de job ativo
        job_dup = enqueue_enrichment_job(self.db_path, "p_legacy", max_attempts=3)
        self.assertEqual(job["job_id"], job_dup["job_id"])

        save_job_checkpoint(self.db_path, job["job_id"], "cnpj_qsa", {"cnpj": "12345678000199"})
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE enrichment_jobs SET status = 'running' WHERE job_id = ?", (job["job_id"],))
        conn.commit()
        conn.close()

        recovered = recover_interrupted_jobs(self.db_path)
        self.assertEqual(recovered, 1)

        fail_enrichment_job(self.db_path, job["job_id"], "Timeout temporário")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        jrow = conn.execute("SELECT * FROM enrichment_jobs WHERE job_id = ?", (job["job_id"],)).fetchone()
        conn.close()
        self.assertEqual(jrow["status"], "pending")
        self.assertEqual(jrow["current_stage"], "cnpj_qsa")
        self.assertEqual(jrow["attempts"], 2)

        # Reaproveita discovery_cache e source_usage
        cache_store(self.db_path, "cnpj_qsa", {"cnpj": "12345678000199"}, {"socios": ["Carlos Mendes"]})
        cached = cache_lookup(self.db_path, "cnpj_qsa", {"cnpj": "12345678000199"})
        self.assertEqual(cached["socios"], ["Carlos Mendes"])
        ok, used = source_quota_available(self.db_path, "cnpj_qsa", 100)
        self.assertTrue(ok)
        self.assertEqual(used, 0)


if __name__ == "__main__":
    unittest.main()
