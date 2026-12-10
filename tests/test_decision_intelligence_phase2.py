import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as gestao_app
from decision_intelligence import (
    DecisionIntelligencePipeline,
    QueryBudget,
    classify_lead_url,
    extract_person_candidates_from_company_name,
    extract_valid_cnpjs,
    is_valid_cnpj,
    validate_company_link,
)
from search_providers import (
    DuckDuckGoHtmlProvider,
    SearchProviderRouter,
    SerperSearchProvider,
    TavilySearchProvider,
)
from decision_intelligence_schema import upsert_decision_maker, upsert_professional_contact, add_evidence


class TestDecisionIntelligencePhase2(unittest.TestCase):
    def setUp(self):
        self.fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.original_db = gestao_app.DB_NAME
        gestao_app.DB_NAME = self.db_path
        gestao_app.app.config["TESTING"] = True
        gestao_app.init_db()

        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            """INSERT INTO leads (place_id, nome, nicho, bairro, telefone, whatsapp_link, link_inicial, status, do_not_contact)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("p_full", "Clínica Alfa Odontologia", "Odontologia", "Moema, São Paulo - SP", "(11) 99999-1111", "https://wa.me/5511999991111", "https://clinicaalfa.com.br", "Novo", 0),
                ("p_nosite", "Adega Beta Bebidas", "Adega", "Campinas - SP", "(19) 98888-2222", "https://wa.me/5519988882222", "", "Novo", 0),
                ("p_dnc", "Empresa Bloqueada", "Advocacia", "São Paulo - SP", "", "", "", "Novo", 1),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        gestao_app.DB_NAME = self.original_db
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_cnpj_math_and_company_link_validation(self):
        self.assertTrue(is_valid_cnpj("00.000.000/0001-91"))
        self.assertFalse(is_valid_cnpj("11.111.111/1111-11"))
        self.assertFalse(is_valid_cnpj("12.345.678/0001-00"))
        self.assertEqual(extract_valid_cnpjs("CNPJ: 00.000.000/0001-91 e 12.345.678/0001-00"), ["00000000000191"])

        ok, conf, _ = validate_company_link(
            "Clínica Alfa", "São Paulo",
            {"razao_social": "CLINICA ALFA ODONTOLOGIA LTDA", "nome_fantasia": "Clinica Alfa", "municipio": "SAO PAULO"},
        )
        self.assertTrue(ok)
        self.assertGreaterEqual(conf, 75)

        bad, _, _ = validate_company_link(
            "Clínica Alfa", "São Paulo",
            {"razao_social": "PADARIA ESTRELA DO SUL LTDA", "nome_fantasia": "", "municipio": "CURITIBA"},
        )
        self.assertFalse(bad)

    def test_cnpj_rejects_a_similar_clinic_at_a_different_address(self):
        matched, _, _ = validate_company_link(
            "+ Sorriso Odontologia | Belford Roxo", "Belford Roxo",
            {"razao_social": "Bel Sorriso Odontologia Especializada", "municipio": "Belford Roxo",
             "uf": "RJ", "logradouro": "Retiro da Imprensa", "numero": "1385"},
            lead_address="R. João Fernandes Neto, 1422 - Centro, Belford Roxo - RJ", lead_uf="RJ",
        )
        self.assertFalse(matched)

    def test_cnpj_confirms_named_clinic_at_matching_establishment(self):
        matched, confidence, _ = validate_company_link(
            "Clínica Freire Odontologia", "Campos dos Goytacazes",
            {"razao_social": "Freire Clínica Odontológica Ltda", "municipio": "Campos dos Goytacazes",
             "uf": "RJ", "logradouro": "Avenida Pelinca", "numero": "351"},
            lead_address="Av. Pelinca, 351 - Parque Tamandaré, Campos dos Goytacazes - RJ", lead_uf="RJ",
        )
        self.assertTrue(matched)
        self.assertGreaterEqual(confidence, 75)

    def test_cnpj_confirms_short_brand_at_matching_shopping_address(self):
        matched, confidence, _ = validate_company_link(
            "BG Odontologia - Dra. Gabriela N. P. Moço", "Armação dos Búzios",
            {"razao_social": "BG Odonto Prime Ltda", "nome_fantasia": "BG Odontologia",
             "municipio": "Armação dos Búzios", "uf": "RJ",
             "logradouro": "Avenida José Bento Ribeiro Dantas", "numero": "4998"},
            lead_address="Condomínio Porto Bello Center - Av. José Bento Ribeiro Dantas, nº 4998 - sala 04",
            lead_uf="RJ",
        )
        self.assertTrue(matched)
        self.assertGreaterEqual(confidence, 75)

    def test_generic_listing_name_does_not_search_linkedin(self):
        def unexpected_fetch(url):
            self.fail(f"Unexpected external lookup for a generic name: {url}")

        pipe = DecisionIntelligencePipeline(self.db_path, http_fetch=unexpected_fetch)
        result = pipe._step_linkedin(
            {"place_id": "p_full", "nome": "Especialista em estética facial", "bairro": "Aguaí - SP"},
            QueryBudget(max_queries=3),
        )
        self.assertEqual([], result)

    def test_recursive_pipeline_with_qsa_fallback_and_cache(self):
        def fake_fetch(url):
            if "clinicaalfa.com.br" in url:
                return 200, "<html><body>CNPJ 00.000.000/0001-91 Contato: contabil@clinicaalfa.com.br</body></html>"
            if "brasilapi.com.br" in url:
                raise RuntimeError("BrasilAPI 503")
            if "receitaws.com.br" in url:
                return 200, json.dumps({
                    "nome": "CLINICA ALFA ODONTOLOGIA LTDA",
                    "fantasia": "Clinica Alfa",
                    "porte": "ME",
                    "municipio": "SAO PAULO",
                    "uf": "SP",
                    "email": "contato@clinicaalfa.com.br",
                    "qsa": [{"nome": "Roberto Almeida", "qual": "Sócio-Administrador"}],
                })
            if "duckduckgo.com" in url and "linkedin.com" in url:
                return 200, """<div class="result"><a class="result__a" href="https://www.linkedin.com/in/roberto-almeida-odonto">Roberto Almeida - Sócio Diretor - Clínica Alfa</a><div class="result__snippet">Sócio na Clínica Alfa em São Paulo</div></div>"""
            if "duckduckgo.com" in url and "Roberto" in url:
                return 200, """<div class="result"><a class="result__a" href="https://clinicaalfa.com.br/equipe">Equipe Clínica Alfa</a><div class="result__snippet">Roberto Almeida - roberto@clinicaalfa.com.br - Diretoria</div></div>"""
            return 200, "<html><body></body></html>"

        pipeline = DecisionIntelligencePipeline(self.db_path, http_fetch=fake_fetch)
        # Simula _safe_public_url verdadeiro para domínio fictício no teste unitário
        import decision_intelligence as di_mod
        orig_safe = di_mod._safe_public_url
        di_mod._safe_public_url = lambda _u: True
        try:
            res = pipeline.investigate_lead("p_full", max_queries=12)
        finally:
            di_mod._safe_public_url = orig_safe

        self.assertEqual(res["status"], "completed")
        self.assertFalse(res["whatsapp_fallback_used"])
        self.assertGreaterEqual(len(res["decision_makers"]), 1)
        dm_names = [d["full_name"] for d in res["decision_makers"]]
        self.assertIn("Roberto Almeida", dm_names)
        emails = {c["normalized_value"]: c for c in res["contacts"] if c["contact_type"] == "email"}
        self.assertIn("roberto@clinicaalfa.com.br", emails)
        self.assertIn("contabil@clinicaalfa.com.br", emails)
        self.assertEqual(emails["contabil@clinicaalfa.com.br"]["contact_role"], "contabilidade")

        # Segunda execução deve reaproveitar cache
        di_mod._safe_public_url = lambda _u: True
        try:
            res_cached = pipeline.investigate_lead("p_full", max_queries=12)
        finally:
            di_mod._safe_public_url = orig_safe
        self.assertGreater(res_cached["cache_hits"], 0)

    def test_qsa_links_only_a_nominal_email_to_the_matching_partner(self):
        lead = {"place_id": "p_full", "nome": "Clínica Alfa Odontologia", "bairro": "São Paulo - SP"}
        payload = {
            "razao_social": "Clínica Alfa Odontologia Ltda", "municipio": "São Paulo",
            "source": "cnpjws_cnpj", "source_url": "https://publica.cnpj.ws/cnpj/00000000000191",
            "qsa": [
                {"nome": "Laura Beatriz Medeiros", "qualificacao": "Sócia-Administradora"},
                {"nome": "Roberto Almeida", "qualificacao": "Sócio"},
            ],
        }
        pipeline = DecisionIntelligencePipeline(self.db_path)
        for email in ("laura@lmedeiros.com.br", "laura@contabilidade.com.br", "consultorioalfa@gmail.com"):
            with patch.object(pipeline, "_fetch_cnpj_data", return_value=({**payload, "email": email}, None)):
                pipeline._step_cnpj_qsa(lead, ["00000000000191"], QueryBudget())
        with sqlite3.connect(self.db_path) as conn:
            contacts = conn.execute(
                """SELECT c.contact_value, d.full_name, e.source_url FROM decision_maker_contacts c
                   JOIN decision_makers d ON d.id = c.decision_maker_id
                   JOIN decision_maker_evidence e ON e.contact_id = c.id WHERE c.contact_role = 'decisor'"""
            ).fetchall()
        conn.close()
        self.assertEqual(contacts, [("laura@lmedeiros.com.br", "Laura Beatriz Medeiros", payload["source_url"])])

    def test_cnpj_source_without_email_is_supplemented_and_cached(self):
        pipeline = DecisionIntelligencePipeline(self.db_path)
        registry = {"razao_social": "Clínica Alfa", "qsa": [{"nome_socio": "Laura Medeiros"}]}
        secondary = {"nome": "Clínica Alfa", "email": "laura@lmedeiros.com.br"}
        with patch.object(pipeline, "_http_get", side_effect=[
            (200, json.dumps(registry)), (200, json.dumps(secondary)),
        ]) as fetch:
            data, error = pipeline._fetch_cnpj_data("00000000000191", QueryBudget(max_queries=2))
            cached, _ = pipeline._fetch_cnpj_data("00000000000191", QueryBudget(max_queries=0))
        self.assertIsNone(error)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(data, cached)
        self.assertEqual(data["qsa"][0]["nome"], "Laura Medeiros")
        self.assertEqual(data["source"], "brasilapi_cnpj")
        self.assertEqual(data["email"], secondary["email"])
        self.assertEqual(data["email_source_url"], "https://receitaws.com.br/v1/cnpj/00000000000191")

    def test_searches_other_partner_and_rejects_unattributed_channels(self):
        first = upsert_decision_maker(
            self.db_path, "p_full", "Roberto Almeida", role_category="socio",
            has_role_evidence=True, validation_status="CONFIRMADO",
        )
        second = upsert_decision_maker(
            self.db_path, "p_full", "Laura Medeiros", role_category="socio",
            has_role_evidence=True, validation_status="CONFIRMADO",
        )
        contact = upsert_professional_contact(
            self.db_path, "p_full", "email", "roberto@clinicaalfa.com.br",
            decision_maker_id=first, contact_role="decisor", has_role_evidence=True,
            validation_status="CONFIRMADO",
        )
        add_evidence(self.db_path, "p_full", source="site_institucional", evidence_type="contato",
                     source_url="https://clinicaalfa.com.br/equipe", decision_maker_id=first, contact_id=contact)
        lead = {
            "place_id": "p_full", "nome": "Clínica Alfa Odontologia", "bairro": "São Paulo - SP",
            "link_inicial": "https://clinicaalfa.com.br", "telefone": "(11) 97856-3681",
        }
        queries = []

        def search(query, budget, recursive=False):
            queries.append(query)
            budget.consume("web_search", recursive=recursive)
            if '"Clínica Alfa Odontologia"' in query:
                return [], None
            return [
                {"url": "https://clinicaalfa.com.br/equipe", "title": "Laura Medeiros",
                 "snippet": "WhatsApp direto de Laura Medeiros: (11) 97856-3681"},
                {"url": "https://clinicaalfa.com.br/laura", "title": "Laura Medeiros",
                 "snippet": "WhatsApp direto de Laura Medeiros: (11) 96785-4321"},
                {"url": "https://outro.test/fone", "title": "Laura Medeiros",
                 "snippet": "WhatsApp direto de Laura Medeiros: (11) 96782-4321 - São Paulo"},
                {"url": "https://perfil.test/dentista", "title": "Laura Medeiros - dentista em São Paulo",
                 "snippet": "laura.medeiros@perfil.test / contato@perfil.test"},
                {"url": "https://perfil.test/terceiro", "title": "Laura Rodrigues - dentista em São Paulo",
                 "snippet": "laura.medeiros@outro.test"},
            ], None

        pipeline = DecisionIntelligencePipeline(self.db_path)
        with patch.object(pipeline, "_search_web_public", side_effect=search):
            pipeline._step_recursive_web_search(lead, QueryBudget(max_recursive_queries=2))
        self.assertEqual(len(queries), 2)
        self.assertTrue(all('"Laura Medeiros"' in q for q in queries))
        self.assertIn("São Paulo", queries[1])
        with sqlite3.connect(self.db_path) as conn:
            contacts = conn.execute(
                "SELECT contact_type, contact_value FROM decision_maker_contacts WHERE decision_maker_id = ?",
                (second,),
            ).fetchall()
        conn.close()
        self.assertCountEqual(contacts, [("whatsapp", "5511967854321"), ("email", "laura.medeiros@perfil.test")])

    def test_no_site_no_linkedin_uses_whatsapp_fallback_and_handles_block(self):
        def blocked_fetch(url):
            return 202, "<html><body>anomaly-modal captcha</body></html>"

        pipeline = DecisionIntelligencePipeline(self.db_path, http_fetch=blocked_fetch)
        res = pipeline.investigate_lead("p_nosite", max_queries=6)
        self.assertEqual(res["status"], "completed")
        self.assertTrue(res["whatsapp_fallback_used"])
        self.assertEqual(len(res["decision_makers"]), 0)
        wpp = [c for c in res["contacts"] if c["contact_type"] == "whatsapp"]
        self.assertEqual(len(wpp), 1)
        # Sem evidência explícita de recepção/proprietário, mantém nao_classificado
        self.assertEqual(wpp[0]["contact_role"], "nao_classificado")
        # Evidências inconclusivas registradas
        self.assertTrue(any("inconclusiv" in e["raw_excerpt"].lower() for e in res["evidences"]))

    def test_respects_do_not_contact(self):
        pipeline = DecisionIntelligencePipeline(self.db_path, http_fetch=lambda _u: (200, ""))
        res = pipeline.investigate_lead("p_dnc")
        self.assertEqual(res["status"], "blocked_dnc")
        self.assertEqual(res["queries_used"], 0)

    def test_search_provider_fallback_circuit_breaker_and_name_candidates(self):
        calls = []

        def serper_fail(url, payload, headers, timeout):
            calls.append("serper")
            return 429, "{}"

        def tavily_ok(url, payload, headers, timeout):
            calls.append("tavily")
            return 200, json.dumps({"results": [{"title": "Carlos - Sócio", "url": "https://linkedin.com/in/carlos", "content": "Sócio"}]})

        router = SearchProviderRouter(
            providers=[
                SerperSearchProvider(api_key="fake-serper", http_post=serper_fail),
                TavilySearchProvider(api_key="fake-tavily", http_post=tavily_ok),
                DuckDuckGoHtmlProvider(),
            ],
            cooldown_seconds=120,
        )
        res1, used1, _ = router.search("query 1")
        self.assertEqual(used1, "tavily")
        self.assertEqual(len(res1), 1)
        # Na segunda chamada, serper deve estar com circuito aberto e não ser chamado
        res2, used2, _ = router.search("query 2")
        self.assertEqual(used2, "tavily")
        self.assertEqual(calls.count("serper"), 1)
        self.assertEqual(calls.count("tavily"), 2)

        self.assertEqual(classify_lead_url("https://www.instagram.com/drapaula")[0], "instagram")
        self.assertEqual(classify_lead_url("https://alvorecerpsiquiatria.com.br/")[0], "own_site")

        cands = extract_person_candidates_from_company_name("Dr. Alexandre Maranhão - Psiquiatra em Ribeirão Preto")
        self.assertIn("Alexandre Maranhão", cands)
        self.assertEqual(extract_person_candidates_from_company_name("Adega Central Bebidas"), [])


if __name__ == "__main__":
    unittest.main()
