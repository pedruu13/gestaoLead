import os
import sqlite3
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch

import app as gestao_app
from decision_intelligence import DecisionIntelligencePipeline, should_use_gemini_selectively
from decision_intelligence_schema import (
    acquire_di_worker_lock,
    add_evidence,
    cancel_enrichment_job,
    claim_next_enrichment_job,
    enqueue_enrichment_job,
    get_enrichment_queue_status,
    get_lead_intelligence_snapshot,
    is_job_cancelled,
    recover_interrupted_jobs,
    release_di_worker_lock,
    upsert_decision_maker,
    upsert_professional_contact,
)
from search_providers import DuckDuckGoHtmlProvider, SearchProviderRouter, SerperSearchProvider, TavilySearchProvider


class TestDecisionIntelligencePhase4(unittest.TestCase):
    def setUp(self):
        self.fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.original_db = gestao_app.DB_NAME
        gestao_app.DB_NAME = self.db_path
        gestao_app.app.config["TESTING"] = True
        gestao_app.init_db()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO leads (place_id, nome, nicho, bairro, telefone, status, do_not_contact) VALUES (?, ?, ?, ?, ?, ?, 0)",
            ("p4_ok", "Mega Adega Exemplo", "Adega", "Tatuapé, São Paulo", "11999990001", "Novo"),
        )
        conn.execute(
            "INSERT INTO leads (place_id, nome, nicho, bairro, telefone, status, do_not_contact, do_not_contact_reason) VALUES (?, ?, ?, ?, ?, ?, 1, 'Solicitou opt-out')",
            ("p4_dnc", "Empresa Bloqueada Ltda", "Joalheria", "Moema, São Paulo", "11999990002", "Novo"),
        )
        conn.commit()
        conn.close()
        self.client = gestao_app.app.test_client()

    def tearDown(self):
        cancel_enrichment_job(self.db_path)
        gestao_app.DB_NAME = self.original_db
        if os.path.exists(self.db_path):
            try:
                os.remove(self.db_path)
            except OSError:
                pass

    def _login(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user"] = "tester"

    def test_auth_required_and_ui_renders_phase4_elements(self):
        # Sem autenticação deve bloquear API e página
        r_unauth = self.client.get("/api/leads/p4_ok/decision-intelligence")
        self.assertIn(r_unauth.status_code, (401, 302))
        r_batch_unauth = self.client.post("/api/decision-intelligence/batch", json={})
        self.assertIn(r_batch_unauth.status_code, (401, 302))

        self._login()
        r_detail = self.client.get("/leads/p4_ok")
        self.assertEqual(r_detail.status_code, 200)
        html_detail = r_detail.get_data(as_text=True)
        self.assertIn("Inteligência Comercial", html_detail)
        self.assertIn("Investigar decisores", html_detail)
        self.assertIn("Aprofundar investigação", html_detail)

        r_crm = self.client.get("/crm")
        self.assertEqual(r_crm.status_code, 200)
        self.assertIn("Investigar Decisores (Lote)", r_crm.get_data(as_text=True))

    def test_snapshot_api_security_dnc_and_duplicate_review(self):
        self._login()
        dm1 = upsert_decision_maker(
            self.db_path, "p4_ok", "Douglas Bianchi", role_title="Sócio-Administrador",
            role_category="socio", has_role_evidence=True, identity_confidence=85,
            company_link_confidence=80, validation_status="CONFIRMADO", cpf_mask="***123456**",
        )
        dm2 = upsert_decision_maker(
            self.db_path, "p4_ok", "Douglas Bianchi", role_title="Diretor",
            role_category="diretor", has_role_evidence=True, identity_confidence=75,
            company_link_confidence=70, validation_status="PROVAVEL",
            linkedin_url="https://br.linkedin.com/in/douglas-bianchi-exemplo",
        )
        upsert_professional_contact(
            self.db_path, "p4_ok", "email", "douglas@megaadega.com.br",
            decision_maker_id=dm1, contact_role="decisor", has_role_evidence=True, contact_confidence=80,
        )
        upsert_professional_contact(
            self.db_path, "p4_ok", "linkedin", "https://br.linkedin.com/in/douglas-bianchi-exemplo",
            decision_maker_id=dm2, contact_role="decisor", has_role_evidence=True, contact_confidence=75,
        )
        upsert_professional_contact(
            self.db_path, "p4_ok", "email", "contato@megaadega.com.br",
            contact_role="institucional", has_role_evidence=True, contact_confidence=65,
        )
        add_evidence(
            self.db_path, "p4_ok", source="brasilapi_cnpj", evidence_type="vinculo_empresarial",
            source_priority=2, source_url="https://brasilapi.com.br/api/cnpj/v1/00000000000100",
            raw_excerpt="QSA: DOUGLAS BIANCHI", decision_maker_id=dm1,
        )

        with patch.dict(os.environ, {"SERPER_API_KEY": "secret-serper-val", "GEMINI_API_KEY": "secret-gemini-val"}):
            res = self.client.get("/api/leads/p4_ok/decision-intelligence")
            self.assertEqual(res.status_code, 200)
            body_text = res.get_data(as_text=True)
            self.assertNotIn("secret-serper-val", body_text)
            self.assertNotIn("secret-gemini-val", body_text)
            data = res.get_json()
            self.assertEqual(len(data["contacts_grouped"]["direct"]), 1)
            self.assertEqual(len(data["contacts_grouped"]["professional_profiles"]), 1)
            self.assertEqual(len(data["contacts_grouped"]["institutional"]), 1)
            self.assertEqual(len(data["potential_duplicates"]), 1)

        # Revisão manual: unificar duplicidade
        r_merge = self.client.post(
            "/api/leads/p4_ok/decision-intelligence/duplicates/resolve",
            json={"keep_id": dm1, "other_id": dm2, "action": "merge"},
        )
        self.assertEqual(r_merge.status_code, 200)
        snap_after = get_lead_intelligence_snapshot(self.db_path, "p4_ok")
        self.assertEqual(len(snap_after["decision_makers"]), 1)
        self.assertEqual(len(snap_after["potential_duplicates"]), 0)

        # do_not_contact deve bloquear investigação individual
        r_dnc = self.client.post("/api/leads/p4_dnc/decision-intelligence/investigate", json={"mode": "standard"})
        self.assertEqual(r_dnc.status_code, 409)

    def test_queue_concurrency_cancel_recovery_and_batch(self):
        self._login()
        job = enqueue_enrichment_job(self.db_path, "p4_ok", mode="deep")
        self.assertEqual(job["status"], "pending")

        # Concorrência: 2 threads tentando pegar o mesmo job -> apenas 1 ganha
        claimed = []
        lock = threading.Lock()

        def try_claim(wid):
            j = claim_next_enrichment_job(self.db_path, worker_id=wid)
            with lock:
                claimed.append(j)

        t1 = threading.Thread(target=try_claim, args=("w1",))
        t2 = threading.Thread(target=try_claim, args=("w2",))
        t1.start(); t2.start(); t1.join(); t2.join()
        non_null = [c for c in claimed if c is not None]
        self.assertEqual(len(non_null), 1)

        # Recuperação após reinicialização: job em running volta para pending
        recovered = recover_interrupted_jobs(self.db_path)
        self.assertEqual(recovered, 1)
        q = get_enrichment_queue_status(self.db_path, place_id="p4_ok")
        self.assertEqual(q["lead_job"]["status"], "pending")

        # Cancelamento
        r_cancel = self.client.post("/api/leads/p4_ok/decision-intelligence/cancel")
        self.assertEqual(r_cancel.status_code, 200)
        self.assertTrue(is_job_cancelled(self.db_path, job["job_id"]))

        # Batch respeita do_not_contact e não dispara chamadas reais quando worker é mockado
        with patch("app.start_decision_intelligence_worker") as mock_worker:
            r_batch = self.client.post(
                "/api/decision-intelligence/batch",
                json={"place_ids": ["p4_ok", "p4_dnc"], "mode": "standard"},
            )
            self.assertEqual(r_batch.status_code, 202)
            bdata = r_batch.get_json()
            self.assertEqual(bdata["enqueued_count"], 1)
            self.assertEqual(bdata["blocked_dnc_count"], 1)
            self.assertEqual(mock_worker.call_count, 1)

    def test_selective_gemini_and_memory_budget(self):
        ok_clear, reason_clear = should_use_gemini_selectively(
            [{"role_category": "socio", "validation_status": "CONFIRMADO"}],
            [{"source": "brasilapi_cnpj"}],
            mode="standard",
        )
        self.assertFalse(ok_clear)
        self.assertEqual(reason_clear, "selective_skip_already_clear")

        ok_deep, reason_deep = should_use_gemini_selectively(
            [{"role_category": "socio", "validation_status": "CONFIRMADO"}],
            [{"source": "brasilapi_cnpj"}],
            mode="deep",
        )
        self.assertTrue(ok_deep)
        self.assertEqual(reason_deep, "deep_mode")

        # Medição de memória do ciclo de snapshot + fila (compatível com VPS Oracle)
        tracemalloc.start()
        for _ in range(10):
            get_lead_intelligence_snapshot(self.db_path, "p4_ok")
            get_enrichment_queue_status(self.db_path)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLess(peak_bytes, 10 * 1024 * 1024)

    def test_cross_process_lock_429_circuit_and_invalid_batch_limit(self):
        self._login()
        # 1. Lock cross-processo impede segundo adquirente enquanto ativo e libera ao soltar
        lp = acquire_di_worker_lock(self.db_path)
        self.assertIsNotNone(lp)
        self.assertIsNone(acquire_di_worker_lock(self.db_path))
        release_di_worker_lock(lp)
        lp2 = acquire_di_worker_lock(self.db_path)
        self.assertIsNotNone(lp2)
        release_di_worker_lock(lp2)

        # 2. HTTP 429 + timeout abre circuit breaker e faz fallback limpo
        router = SearchProviderRouter(providers=[
            SerperSearchProvider(api_key="k1", http_post=lambda u, p, h, t: (429, "{}")),
            TavilySearchProvider(api_key="k2", http_post=lambda u, p, h, t: (_ for _ in ()).throw(TimeoutError("timeout"))),
            DuckDuckGoHtmlProvider(http_get=lambda u, h, t: (200, '<div class="result"><a class="result__a" href="https://ok.com">OK</a><div class="result__snippet">ok</div></div>')),
        ])
        res, prov, err = router.search("adega")
        self.assertIsNone(err)
        self.assertEqual(prov, "duckduckgo_html")
        self.assertTrue(router.circuits["serper"].is_open())

        # 3. Validação de parâmetro limit inválido no /batch -> 400 e batch sem place_ids -> 202
        r_bad = self.client.post("/api/decision-intelligence/batch", json={"limit": "abc"})
        self.assertEqual(r_bad.status_code, 400)
        with patch("app.start_decision_intelligence_worker"):
            r_auto = self.client.post("/api/decision-intelligence/batch", json={"limit": 5})
            self.assertEqual(r_auto.status_code, 202)
            self.assertGreaterEqual(r_auto.get_json()["enqueued_count"], 1)


if __name__ == "__main__":
    unittest.main()
