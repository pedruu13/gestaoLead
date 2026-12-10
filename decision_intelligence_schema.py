import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

from discovery_engine import init_discovery_schema


ALLOWED_DECISOR_ROLES = {
    "nao_classificado",
    "proprietario",
    "socio",
    "diretor",
    "administrador",
    "recepcao",
    "contabilidade",
    "comercial",
    "outro",
}

EVIDENCE_REQUIRED_ROLES = {"proprietario", "socio", "administrador", "recepcao", "contabilidade"}

ALLOWED_CONTACT_TYPES = {
    "email", "phone", "whatsapp", "linkedin", "instagram", "facebook", "website", "outro",
}

ALLOWED_CONTACT_ROLES = {
    "nao_classificado", "decisor", "recepcao", "contabilidade", "comercial", "institucional",
}

EVIDENCE_REQUIRED_CONTACT_ROLES = {"decisor", "recepcao", "contabilidade"}

ALLOWED_JOB_STAGES = (
    "init", "linkedin", "cnpj_qsa", "web_search", "site", "social", "whatsapp", "done",
)


def _normalize_text(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", text.casefold()).strip()


def _connect(db_name):
    conn = sqlite3.connect(db_name, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _clamp_confidence(value):
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return 0


def init_decision_intelligence_schema(connection):
    """Inicializa e migra de forma idempotente as tabelas da Fase 1 de Decisores B2B."""
    init_discovery_schema(connection)

    existing_lead_cols = {
        row[1] for row in connection.execute("PRAGMA table_info(leads)").fetchall()
    }
    for column, definition in {
        "cnpj": "TEXT",
        "razao_social": "TEXT",
        "porte": "TEXT",
        "decisores_status": "TEXT DEFAULT 'pending'",
    }.items():
        if column not in existing_lead_cols:
            connection.execute(f"ALTER TABLE leads ADD COLUMN {column} {definition}")

    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_leads_cnpj ON leads(cnpj) WHERE cnpj IS NOT NULL AND cnpj != ''"
    )

    connection.execute("""CREATE TABLE IF NOT EXISTS decision_makers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        place_id TEXT NOT NULL,
        full_name TEXT NOT NULL,
        normalized_name TEXT NOT NULL,
        role_title TEXT NOT NULL DEFAULT '',
        role_category TEXT NOT NULL DEFAULT 'nao_classificado',
        is_primary INTEGER NOT NULL DEFAULT 0,
        identity_confidence INTEGER NOT NULL DEFAULT 0,
        company_link_confidence INTEGER NOT NULL DEFAULT 0,
        validation_status TEXT NOT NULL DEFAULT 'NAO_VERIFICADO',
        dedup_strong_key TEXT,
        possible_duplicate_of INTEGER,
        decision_power INTEGER NOT NULL DEFAULT 0,
        notes TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(place_id, dedup_strong_key)
    )""")
    existing_dm_cols = {
        row[1] for row in connection.execute("PRAGMA table_info(decision_makers)").fetchall()
    }
    if "decision_power" not in existing_dm_cols:
        connection.execute("ALTER TABLE decision_makers ADD COLUMN decision_power INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dm_place_id ON decision_makers(place_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dm_norm_name ON decision_makers(place_id, normalized_name)"
    )

    connection.execute("""CREATE TABLE IF NOT EXISTS decision_maker_contacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        place_id TEXT NOT NULL,
        decision_maker_id INTEGER,
        contact_type TEXT NOT NULL,
        contact_value TEXT NOT NULL,
        normalized_value TEXT NOT NULL,
        contact_role TEXT NOT NULL DEFAULT 'nao_classificado',
        contact_confidence INTEGER NOT NULL DEFAULT 0,
        is_public_professional INTEGER NOT NULL DEFAULT 1,
        is_primary INTEGER NOT NULL DEFAULT 0,
        validation_status TEXT NOT NULL DEFAULT 'NAO_VERIFICADO',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_dmc_unique_contact
        ON decision_maker_contacts(
            place_id,
            COALESCE(decision_maker_id, 0),
            contact_type,
            normalized_value
        )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dmc_place_id ON decision_maker_contacts(place_id)"
    )

    connection.execute("""CREATE TABLE IF NOT EXISTS decision_maker_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        place_id TEXT NOT NULL,
        decision_maker_id INTEGER,
        contact_id INTEGER,
        source TEXT NOT NULL,
        source_priority INTEGER NOT NULL DEFAULT 6,
        source_url TEXT NOT NULL DEFAULT '',
        evidence_type TEXT NOT NULL,
        raw_excerpt TEXT NOT NULL DEFAULT '',
        confidence_delta INTEGER NOT NULL DEFAULT 0,
        collected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dme_place_id ON decision_maker_evidence(place_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dme_dm_id ON decision_maker_evidence(decision_maker_id)"
    )

    connection.execute("""CREATE TABLE IF NOT EXISTS enrichment_jobs (
        job_id TEXT PRIMARY KEY,
        place_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        current_stage TEXT NOT NULL DEFAULT 'init',
        checkpoint_json TEXT NOT NULL DEFAULT '{}',
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        next_retry_at TIMESTAMP,
        worker_id TEXT DEFAULT '',
        worker_heartbeat_at TIMESTAMP,
        last_error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP
    )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_ej_status_retry ON enrichment_jobs(status, next_retry_at, created_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_ej_place_id ON enrichment_jobs(place_id)"
    )
    connection.commit()


def classify_role_with_evidence(requested_role, has_explicit_evidence=False):
    """Impede classificar proprietário/recepção/contabilidade sem evidência explícita."""
    role = str(requested_role or "nao_classificado").strip().lower()
    if role not in ALLOWED_DECISOR_ROLES:
        return "nao_classificado"
    if role in EVIDENCE_REQUIRED_ROLES and not has_explicit_evidence:
        return "nao_classificado"
    return role


def classify_contact_role_with_evidence(requested_role, has_explicit_evidence=False):
    """Impede classificar contato como decisor/recepção/contabilidade sem evidência explícita."""
    role = str(requested_role or "nao_classificado").strip().lower()
    if role not in ALLOWED_CONTACT_ROLES:
        return "nao_classificado"
    if role in EVIDENCE_REQUIRED_CONTACT_ROLES and not has_explicit_evidence:
        return "nao_classificado"
    return role


def normalize_strong_key(linkedin_url="", email="", cpf_mask="", source_person_id=""):
    """
    Retorna chave forte de deduplicação somente quando há identificador inequívoco.
    Nunca usa apenas o nome para evitar fusão automática de pessoas homônimas.
    """
    li = str(linkedin_url or "").strip().lower().rstrip("/")
    if "linkedin.com/in/" in li:
        slug = li.split("linkedin.com/in/")[-1].split("?")[0].strip("/")
        if slug:
            return f"linkedin:{slug}"
    em = str(email or "").strip().lower()
    if "@" in em:
        return f"email:{em}"
    cpf_digits = re.sub(r"[^0-9*]", "", str(cpf_mask or ""))
    if len(cpf_digits) >= 6:
        return f"cpf_mask:{cpf_digits}"
    src_id = str(source_person_id or "").strip()
    if src_id:
        return f"source_person:{src_id}"
    return None


def update_lead_company_profile(db_name, place_id, cnpj=None, razao_social=None, porte=None, decisores_status=None):
    """Atualiza metadados corporativos do lead preservando os demais campos."""
    fields = []
    params = []
    if cnpj is not None:
        digits = re.sub(r"\D", "", str(cnpj))
        fields.append("cnpj = ?")
        params.append(digits)
    if razao_social is not None:
        fields.append("razao_social = ?")
        params.append(str(razao_social).strip())
    if porte is not None:
        fields.append("porte = ?")
        params.append(str(porte).strip())
    if decisores_status is not None:
        fields.append("decisores_status = ?")
        params.append(str(decisores_status).strip())
    if not fields:
        return False
    params.append(place_id)
    conn = _connect(db_name)
    try:
        cur = conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE place_id = ?", params)
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


INSTITUTIONAL_EMAIL_PREFIXES = {
    "contato", "atendimento", "recepcao", "sac", "admin", "administracao", "adm",
    "financeiro", "contabil", "contabilidade", "fiscal", "nfe", "vendas", "comercial",
    "info", "suporte", "ouvidoria", "faleconosco", "agenda", "agendamento",
    "secretaria", "clinicapsiquiatrica", "clinica", "adega", "loja", "escritorio",
}


def is_institutional_email(email):
    em = str(email or "").strip().casefold()
    if "@" not in em:
        return False
    local = em.split("@", 1)[0]
    local_clean = re.sub(r"[^a-z0-9]", "", local)
    return local in INSTITUTIONAL_EMAIL_PREFIXES or local_clean in INSTITUTIONAL_EMAIL_PREFIXES


def compute_decision_power(role_category, role_title="", validation_status="NAO_VERIFICADO"):
    """Calcula poder decisório estritamente por cargo comprovado, nunca apenas por profissão."""
    role = str(role_category or "nao_classificado").strip().lower()
    title = _normalize_text(role_title)
    if role == "proprietario" or (role == "socio" and "socio administrador" in title.replace("-", " ")) or (role == "diretor" and re.search(r"\bceo\b", title)):
        return 95
    if role == "socio":
        return 85
    if role == "diretor":
        return 80
    if role == "administrador":
        return 65
    if role == "comercial":
        return 40
    if role in {"contabilidade", "recepcao"}:
        return 15
    return 0


def _strip_titles_for_match(name):
    cleaned = _normalize_text(name)
    cleaned = re.sub(r"^(?:dr|dra|doutor|doutora)\.?\s+", "", cleaned).strip()
    return cleaned


def upsert_decision_maker(
    db_name,
    place_id,
    full_name,
    role_title="",
    role_category="nao_classificado",
    has_role_evidence=False,
    is_primary=False,
    identity_confidence=0,
    company_link_confidence=0,
    decision_power=None,
    validation_status="NAO_VERIFICADO",
    linkedin_url="",
    email="",
    cpf_mask="",
    source_person_id="",
    notes="",
):
    """
    Insere ou atualiza decisor com deduplicação segura:
    - Com chave forte igual no mesmo place_id -> atualiza sem duplicar.
    - Com chave forte chegando para um CANDIDATO sem chave forte compatível (ex: 'Alexandre Maranhão' -> 'Dr. Alexandre Maranhão') -> promove o candidato.
    - Sem chave forte -> nunca funde homônimos; cria novo registro marcando possible_duplicate_of se houver mesmo nome.
    """
    clean_name = str(full_name or "").strip()
    if not clean_name:
        raise ValueError("Nome do decisor é obrigatório.")
    norm_name = _normalize_text(clean_name)
    safe_role = classify_role_with_evidence(role_category, has_explicit_evidence=has_role_evidence)
    strong_key = normalize_strong_key(
        linkedin_url=linkedin_url, email=email, cpf_mask=cpf_mask, source_person_id=source_person_id
    )
    id_conf = _clamp_confidence(identity_confidence)
    link_conf = _clamp_confidence(company_link_confidence)
    power = _clamp_confidence(
        decision_power if decision_power is not None else compute_decision_power(safe_role, role_title, validation_status)
    )

    conn = _connect(db_name)
    try:
        if strong_key:
            existing = conn.execute(
                "SELECT * FROM decision_makers WHERE place_id = ? AND dedup_strong_key = ?",
                (place_id, strong_key),
            ).fetchone()
            if not existing:
                # Verifica se há CANDIDATO sem chave forte compatível (removendo títulos Dr./Dra.)
                clean_match = _strip_titles_for_match(clean_name)
                cand_rows = conn.execute(
                    "SELECT * FROM decision_makers WHERE place_id = ? AND dedup_strong_key IS NULL AND validation_status = 'CANDIDATO'",
                    (place_id,),
                ).fetchall()
                for cand in cand_rows:
                    if _strip_titles_for_match(cand["full_name"]) == clean_match:
                        existing = cand
                        break
            if existing:
                new_role = safe_role if safe_role != "nao_classificado" else existing["role_category"]
                new_power = max(
                    int(existing["decision_power"] or 0),
                    power,
                    compute_decision_power(new_role, role_title, validation_status),
                )
                conn.execute(
                    """UPDATE decision_makers
                       SET full_name = COALESCE(NULLIF(?, ''), full_name),
                           normalized_name = ?,
                           role_title = COALESCE(NULLIF(?, ''), role_title),
                           role_category = ?,
                           is_primary = MAX(is_primary, ?),
                           identity_confidence = MAX(identity_confidence, ?),
                           company_link_confidence = MAX(company_link_confidence, ?),
                           decision_power = ?,
                           validation_status = CASE WHEN ? NOT IN ('NAO_VERIFICADO', 'CANDIDATO') THEN ? ELSE validation_status END,
                           dedup_strong_key = COALESCE(dedup_strong_key, ?),
                           notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                           updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (
                        clean_name, norm_name, role_title, new_role, int(bool(is_primary)),
                        id_conf, link_conf, new_power, validation_status, validation_status,
                        strong_key, notes, notes, existing["id"],
                    ),
                )
                conn.commit()
                return existing["id"]

        if not strong_key and validation_status == "CANDIDATO":
            clean_match = _strip_titles_for_match(clean_name)
            existing_cand = conn.execute(
                "SELECT * FROM decision_makers WHERE place_id = ? AND dedup_strong_key IS NULL AND validation_status = 'CANDIDATO'",
                (place_id,),
            ).fetchall()
            for cand in existing_cand:
                if _strip_titles_for_match(cand["full_name"]) == clean_match:
                    return cand["id"]

        homonym = conn.execute(
            "SELECT id FROM decision_makers WHERE place_id = ? AND normalized_name = ? ORDER BY id ASC LIMIT 1",
            (place_id, norm_name),
        ).fetchone()
        possible_dup = homonym["id"] if homonym else None

        cur = conn.execute(
            """INSERT INTO decision_makers
               (place_id, full_name, normalized_name, role_title, role_category, is_primary,
                identity_confidence, company_link_confidence, decision_power, validation_status,
                dedup_strong_key, possible_duplicate_of, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                place_id, clean_name, norm_name, str(role_title or "").strip(), safe_role,
                int(bool(is_primary)), id_conf, link_conf, power, validation_status,
                strong_key, possible_dup, str(notes or "").strip(),
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _normalize_contact_value(contact_type, contact_value):
    val = str(contact_value or "").strip()
    if contact_type in {"phone", "whatsapp"}:
        digits = re.sub(r"\D", "", val)
        return digits[-11:] if len(digits) >= 10 else digits
    if contact_type == "email":
        return val.casefold()
    return val.casefold().rstrip("/")


def upsert_professional_contact(
    db_name,
    place_id,
    contact_type,
    contact_value,
    decision_maker_id=None,
    contact_role="nao_classificado",
    has_role_evidence=False,
    contact_confidence=0,
    is_public_professional=True,
    is_primary=False,
    validation_status="NAO_VERIFICADO",
):
    ctype = str(contact_type or "outro").strip().lower()
    if ctype not in ALLOWED_CONTACT_TYPES:
        ctype = "outro"
    clean_val = str(contact_value or "").strip()
    if not clean_val:
        raise ValueError("Valor do contato é obrigatório.")
    norm_val = _normalize_contact_value(ctype, clean_val)
    safe_role = classify_contact_role_with_evidence(contact_role, has_explicit_evidence=has_role_evidence)
    conf = _clamp_confidence(contact_confidence)

    conn = _connect(db_name)
    try:
        existing = conn.execute(
            """SELECT * FROM decision_maker_contacts
               WHERE place_id = ? AND COALESCE(decision_maker_id, 0) = COALESCE(?, 0)
                 AND contact_type = ? AND normalized_value = ?""",
            (place_id, decision_maker_id, ctype, norm_val),
        ).fetchone()
        if existing:
            new_role = safe_role if safe_role != "nao_classificado" else existing["contact_role"]
            conn.execute(
                """UPDATE decision_maker_contacts
                   SET contact_role = ?,
                       contact_confidence = MAX(contact_confidence, ?),
                       is_primary = MAX(is_primary, ?),
                       validation_status = CASE WHEN ? != 'NAO_VERIFICADO' THEN ? ELSE validation_status END,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (new_role, conf, int(bool(is_primary)), validation_status, validation_status, existing["id"]),
            )
            conn.commit()
            return existing["id"]

        cur = conn.execute(
            """INSERT INTO decision_maker_contacts
               (place_id, decision_maker_id, contact_type, contact_value, normalized_value,
                contact_role, contact_confidence, is_public_professional, is_primary, validation_status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                place_id, decision_maker_id, ctype, clean_val, norm_val,
                safe_role, conf, int(bool(is_public_professional)),
                int(bool(is_primary)), validation_status,
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def add_evidence(
    db_name,
    place_id,
    source,
    evidence_type,
    source_priority=6,
    source_url="",
    raw_excerpt="",
    confidence_delta=0,
    decision_maker_id=None,
    contact_id=None,
):
    conn = _connect(db_name)
    try:
        cur = conn.execute(
            """INSERT INTO decision_maker_evidence
               (place_id, decision_maker_id, contact_id, source, source_priority,
                source_url, evidence_type, raw_excerpt, confidence_delta)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                place_id, decision_maker_id, contact_id, str(source).strip(),
                max(1, min(6, int(source_priority))), str(source_url or "").strip(),
                str(evidence_type).strip(), str(raw_excerpt or "")[:1000], int(confidence_delta),
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def enqueue_enrichment_job(db_name, place_id, max_attempts=3, mode="standard"):
    """Cria job persistente respeitando do_not_contact e evitando jobs duplicados ativos."""
    safe_mode = "deep" if str(mode or "").strip().lower() == "deep" else "standard"
    conn = _connect(db_name)
    try:
        lead = conn.execute(
            "SELECT place_id, do_not_contact FROM leads WHERE place_id = ?", (place_id,)
        ).fetchone()
        if not lead:
            raise ValueError("Lead não encontrado para enriquecimento.")
        if int(lead["do_not_contact"] or 0) == 1:
            job_id = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO enrichment_jobs (job_id, place_id, status, current_stage, last_error, finished_at)
                   VALUES (?, ?, 'blocked_dnc', 'init', 'Lead marcado como Não Contatar (do_not_contact).', CURRENT_TIMESTAMP)""",
                (job_id, place_id),
            )
            conn.commit()
            return {"job_id": job_id, "status": "blocked_dnc", "place_id": place_id}

        active = conn.execute(
            "SELECT * FROM enrichment_jobs WHERE place_id = ? AND status IN ('pending', 'running') ORDER BY created_at DESC LIMIT 1",
            (place_id,),
        ).fetchone()
        if active:
            active_dict = dict(active)
            if active_dict["status"] == "pending" and safe_mode == "deep":
                try:
                    cp = json.loads(active_dict.get("checkpoint_json") or "{}")
                except Exception:
                    cp = {}
                cp["mode"] = "deep"
                conn.execute(
                    "UPDATE enrichment_jobs SET checkpoint_json = ?, updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                    (json.dumps(cp, ensure_ascii=False), active_dict["job_id"]),
                )
                conn.commit()
                active_dict["checkpoint_json"] = json.dumps(cp, ensure_ascii=False)
            return active_dict

        job_id = uuid.uuid4().hex
        init_cp = json.dumps({"mode": safe_mode, "progress_pct": 0}, ensure_ascii=False)
        conn.execute(
            """INSERT INTO enrichment_jobs (job_id, place_id, status, current_stage, checkpoint_json, max_attempts)
               VALUES (?, ?, 'pending', 'init', ?, ?)""",
            (job_id, place_id, init_cp, max(1, int(max_attempts))),
        )
        conn.commit()
        return {"job_id": job_id, "place_id": place_id, "status": "pending", "current_stage": "init", "checkpoint_json": init_cp}
    finally:
        conn.close()


def save_job_checkpoint(db_name, job_id, stage, checkpoint_data=None):
    conn = _connect(db_name)
    try:
        conn.execute(
            """UPDATE enrichment_jobs
               SET current_stage = ?, checkpoint_json = ?, worker_heartbeat_at = CURRENT_TIMESTAMP,
                   updated_at = CURRENT_TIMESTAMP
               WHERE job_id = ?""",
            (stage, json.dumps(checkpoint_data or {}, ensure_ascii=False), job_id),
        )
        conn.commit()
    finally:
        conn.close()


def audit_source_usage(db_name):
    """Retorna auditoria consolidada por fonte na tabela source_usage."""
    conn = _connect(db_name)
    try:
        rows = conn.execute(
            """SELECT source,
                      SUM(requests) AS total_requests,
                      SUM(candidates) AS total_candidates,
                      SUM(errors) AS total_errors,
                      SUM(CASE WHEN usage_date = date('now') THEN requests ELSE 0 END) AS today_requests
               FROM source_usage
               GROUP BY source
               ORDER BY total_requests DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()



def fail_enrichment_job(db_name, job_id, error_message, retry_delay_seconds=60, claimed_only=False):
    conn = _connect(db_name)
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT attempts, max_attempts, status FROM enrichment_jobs WHERE job_id = ?", (job_id,)).fetchone()
        allowed_statuses = ("running",) if claimed_only else ("pending", "running")
        if not job or job["status"] not in allowed_statuses:
            return False
        attempts = int(job["attempts"]) + 1
        max_attempts = int(job["max_attempts"])
        if attempts < max_attempts:
            conn.execute(
                """UPDATE enrichment_jobs
                   SET status = 'pending', attempts = ?, next_retry_at = datetime('now', ?), last_error = ?,
                       worker_id = '', updated_at = CURRENT_TIMESTAMP
                   WHERE job_id = ?""",
                (attempts, f"{int(retry_delay_seconds):+d} seconds", str(error_message)[:1000], job_id),
            )
        else:
            conn.execute(
                """UPDATE enrichment_jobs
                   SET status = 'failed', attempts = ?, last_error = ?,
                       worker_id = '', finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                   WHERE job_id = ?""",
                (attempts, str(error_message)[:1000], job_id),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def recover_interrupted_jobs(db_name):
    """Recupera jobs que ficaram em 'running' após reinicialização, mantendo o último checkpoint."""
    conn = _connect(db_name)
    try:
        rows = conn.execute(
            "SELECT job_id, attempts, max_attempts FROM enrichment_jobs WHERE status = 'running'"
        ).fetchall()
        recovered = 0
        for row in rows:
            attempts = int(row["attempts"]) + 1
            if attempts < int(row["max_attempts"]):
                conn.execute(
                    """UPDATE enrichment_jobs
                       SET status = 'pending', attempts = ?, worker_id = '',
                           last_error = 'Recuperado após reinicialização do processo.',
                           updated_at = CURRENT_TIMESTAMP
                       WHERE job_id = ?""",
                    (attempts, row["job_id"]),
                )
            else:
                conn.execute(
                    """UPDATE enrichment_jobs
                       SET status = 'failed', attempts = ?, worker_id = '',
                           last_error = 'Limite de tentativas atingido após reinicialização.',
                           finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                       WHERE job_id = ?""",
                    (attempts, row["job_id"]),
                )
            recovered += 1
        conn.commit()
        return recovered
    finally:
        conn.close()


def cache_lookup(db_name, source, payload):
    serialized = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    cache_key = hashlib.sha256(f"{source}:{serialized}".encode("utf-8")).hexdigest()
    conn = _connect(db_name)
    try:
        row = conn.execute(
            """SELECT payload_json FROM discovery_cache
               WHERE cache_key = ? AND datetime(expires_at) > datetime('now')""",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE discovery_cache SET hit_count = hit_count + 1, updated_at = CURRENT_TIMESTAMP WHERE cache_key = ?",
            (cache_key,),
        )
        conn.commit()
        return json.loads(row["payload_json"])
    finally:
        conn.close()


def cache_store(db_name, source, payload, response_data, ttl_hours=168):
    serialized = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    cache_key = hashlib.sha256(f"{source}:{serialized}".encode("utf-8")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=int(ttl_hours))).strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect(db_name)
    try:
        conn.execute(
            """INSERT OR REPLACE INTO discovery_cache
               (cache_key, source, payload_json, expires_at, hit_count, updated_at)
               VALUES (?, ?, ?, ?, 0, CURRENT_TIMESTAMP)""",
            (cache_key, source, json.dumps(response_data, ensure_ascii=False), expires_at),
        )
        conn.commit()
    finally:
        conn.close()


def audit_source_usage(db_name):
    """Retorna auditoria consolidada por fonte na tabela source_usage."""
    conn = _connect(db_name)
    try:
        rows = conn.execute(
            """SELECT source,
                      SUM(requests) AS total_requests,
                      SUM(candidates) AS total_candidates,
                      SUM(errors) AS total_errors,
                      SUM(CASE WHEN usage_date = date('now') THEN requests ELSE 0 END) AS today_requests
               FROM source_usage
               GROUP BY source
               ORDER BY total_requests DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def source_quota_available(db_name, source, daily_limit):
    conn = _connect(db_name)
    try:
        row = conn.execute(
            "SELECT requests FROM source_usage WHERE usage_date = date('now') AND source = ?",
            (source,),
        ).fetchone()
        used = int(row["requests"]) if row else 0
        return used < int(daily_limit), used
    finally:
        conn.close()


def record_source_usage(db_name, source, requests=0, candidates=0, cost=0, errors=0):
    conn = _connect(db_name)
    try:
        conn.execute(
            """INSERT INTO source_usage (usage_date, source, requests, candidates, estimated_cost_micros, errors)
               VALUES (date('now'), ?, ?, ?, ?, ?)
               ON CONFLICT(usage_date, source) DO UPDATE SET
               requests = requests + excluded.requests,
               candidates = candidates + excluded.candidates,
               estimated_cost_micros = estimated_cost_micros + excluded.estimated_cost_micros,
               errors = errors + excluded.errors""",
            (source, int(requests), int(candidates), int(cost), int(errors)),
        )
        conn.commit()
    finally:
        conn.close()


def audit_source_usage(db_name):
    """Retorna auditoria consolidada por fonte na tabela source_usage."""
    conn = _connect(db_name)
    try:
        rows = conn.execute(
            """SELECT source,
                      SUM(requests) AS total_requests,
                      SUM(candidates) AS total_candidates,
                      SUM(errors) AS total_errors,
                      SUM(CASE WHEN usage_date = date('now') THEN requests ELSE 0 END) AS today_requests
               FROM source_usage
               GROUP BY source
               ORDER BY total_requests DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


STAGE_PROGRESS_MAP = {
    "init": 5,
    "linkedin": 20,
    "cnpj_qsa": 40,
    "web_search": 60,
    "site": 75,
    "social": 85,
    "whatsapp": 92,
    "gemini": 96,
    "done": 100,
}


def claim_next_enrichment_job(db_name, worker_id="worker-1"):
    """Seleciona e trava atomicamente o próximo job pendente da fila persistente."""
    conn = _connect(db_name)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT * FROM enrichment_jobs
               WHERE status = 'pending'
                 AND (next_retry_at IS NULL OR datetime(next_retry_at) <= datetime('now'))
               ORDER BY created_at ASC
               LIMIT 1"""
        ).fetchone()
        if not row:
            conn.commit()
            return None
        cur = conn.execute(
            """UPDATE enrichment_jobs
               SET status = 'running', worker_id = ?,
                   worker_heartbeat_at = CURRENT_TIMESTAMP,
                   updated_at = CURRENT_TIMESTAMP
               WHERE job_id = ? AND status = 'pending'""",
            (worker_id, row["job_id"]),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        updated = conn.execute(
            "SELECT * FROM enrichment_jobs WHERE job_id = ?", (row["job_id"],)
        ).fetchone()
        return dict(updated) if updated else None
    finally:
        conn.close()


def cancel_enrichment_job(db_name, job_id=None, place_id=None):
    """Cancela um job específico, todos os ativos de um place_id ou toda a fila ativa."""
    conn = _connect(db_name)
    try:
        if job_id:
            cur = conn.execute(
                """UPDATE enrichment_jobs
                   SET status = 'cancelled', last_error = 'Cancelado pelo usuário.',
                       finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                   WHERE job_id = ? AND status IN ('pending', 'running')""",
                (job_id,),
            )
        elif place_id:
            cur = conn.execute(
                """UPDATE enrichment_jobs
                   SET status = 'cancelled', last_error = 'Cancelado pelo usuário.',
                       finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                   WHERE place_id = ? AND status IN ('pending', 'running')""",
                (place_id,),
            )
        else:
            cur = conn.execute(
                """UPDATE enrichment_jobs
                   SET status = 'cancelled', last_error = 'Lote cancelado pelo usuário.',
                       finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                   WHERE status IN ('pending', 'running')"""
            )
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def is_job_cancelled(db_name, job_id):
    if not job_id:
        return False
    conn = _connect(db_name)
    try:
        row = conn.execute("SELECT status FROM enrichment_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return bool(row and row["status"] == "cancelled")
    finally:
        conn.close()


def _enrich_job_payload(job_row):
    if not job_row:
        return None
    d = dict(job_row)
    try:
        cp = json.loads(d.get("checkpoint_json") or "{}")
    except Exception:
        cp = {}
    stage = d.get("current_stage") or "init"
    pct = cp.get("progress_pct")
    if pct is None:
        pct = 100 if d.get("status") == "completed" else STAGE_PROGRESS_MAP.get(stage, 0)
    d["mode"] = cp.get("mode", "standard")
    d["progress_pct"] = int(pct)
    return d


def get_enrichment_queue_status(db_name, place_id=None):
    conn = _connect(db_name)
    try:
        counts_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM enrichment_jobs GROUP BY status"
        ).fetchall()
        counts = {r["status"]: int(r["cnt"]) for r in counts_rows}
        running_row = conn.execute(
            """SELECT ej.*, l.nome AS lead_nome
               FROM enrichment_jobs ej
               LEFT JOIN leads l ON l.place_id = ej.place_id
               WHERE ej.status = 'running'
               ORDER BY ej.updated_at DESC LIMIT 1"""
        ).fetchone()
        recent_rows = conn.execute(
            """SELECT ej.*, l.nome AS lead_nome
               FROM enrichment_jobs ej
               LEFT JOIN leads l ON l.place_id = ej.place_id
               ORDER BY ej.created_at DESC LIMIT 12"""
        ).fetchall()
        lead_job = None
        if place_id:
            lj = conn.execute(
                "SELECT * FROM enrichment_jobs WHERE place_id = ? ORDER BY created_at DESC LIMIT 1",
                (place_id,),
            ).fetchone()
            lead_job = _enrich_job_payload(lj)
        pending = counts.get("pending", 0)
        running = counts.get("running", 0)
        completed = counts.get("completed", 0)
        failed = counts.get("failed", 0)
        cancelled = counts.get("cancelled", 0)
        active_total = pending + running
        return {
            "counts": counts,
            "pending": pending,
            "running": running,
            "completed": completed,
            "failed": failed,
            "cancelled": cancelled,
            "active_total": active_total,
            "is_active": active_total > 0,
            "current_job": _enrich_job_payload(running_row),
            "lead_job": lead_job,
            "recent_jobs": [_enrich_job_payload(r) for r in recent_rows],
        }
    finally:
        conn.close()


def detect_potential_duplicate_dms(dms):
    """Identifica possíveis duplicidades para revisão manual sem fundir homônimos automaticamente."""
    groups = {}
    for dm in dms:
        key = _strip_titles_for_match(dm.get("full_name", ""))
        if not key:
            continue
        groups.setdefault(key, []).append(dm)
    duplicates = []
    for norm_name, items in groups.items():
        if len(items) < 2:
            continue
        # Ignora se já foram marcados explicitamente como homônimos distintos revisados
        if all("homonimo_revisado" in str(it.get("notes") or "") for it in items):
            continue
        duplicates.append({
            "normalized_name": norm_name,
            "items": [
                {
                    "id": it["id"],
                    "full_name": it["full_name"],
                    "role_title": it.get("role_title") or "",
                    "role_category": it.get("role_category") or "nao_classificado",
                    "validation_status": it.get("validation_status") or "NAO_VERIFICADO",
                    "dedup_strong_key": it.get("dedup_strong_key") or "",
                }
                for it in items
            ],
        })
    return duplicates


def resolve_duplicate_decision_maker(db_name, place_id, keep_id, other_id, action="merge"):
    """Permite revisão manual explícita de possíveis duplicidades (mesclar ou manter separados)."""
    conn = _connect(db_name)
    try:
        keep_row = conn.execute(
            "SELECT * FROM decision_makers WHERE id = ? AND place_id = ?", (int(keep_id), place_id)
        ).fetchone()
        other_row = conn.execute(
            "SELECT * FROM decision_makers WHERE id = ? AND place_id = ?", (int(other_id), place_id)
        ).fetchone()
        if not keep_row or not other_row or keep_row["id"] == other_row["id"]:
            raise ValueError("Registros inválidos para revisão de duplicidade.")

        if action == "keep_both":
            for r in (keep_row, other_row):
                notes = str(r["notes"] or "")
                if "homonimo_revisado" not in notes:
                    new_notes = f"{notes} | homonimo_revisado".strip(" |")
                    conn.execute("UPDATE decision_makers SET notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (new_notes, r["id"]))
            conn.commit()
            return {"action": "keep_both", "kept_ids": [keep_row["id"], other_row["id"]]}

        # action == "merge": transfere contatos/evidências/campos fortes e remove o registro duplicado
        conn.execute(
            "UPDATE decision_maker_contacts SET decision_maker_id = ? WHERE decision_maker_id = ? AND place_id = ?",
            (keep_row["id"], other_row["id"], place_id),
        )
        conn.execute(
            "UPDATE decision_maker_evidence SET decision_maker_id = ? WHERE decision_maker_id = ? AND place_id = ?",
            (keep_row["id"], other_row["id"], place_id),
        )
        merged_role = keep_row["role_category"] if keep_row["role_category"] != "nao_classificado" else other_row["role_category"]
        merged_title = keep_row["role_title"] or other_row["role_title"] or ""
        merged_key = keep_row["dedup_strong_key"] or other_row["dedup_strong_key"]
        new_status = keep_row["validation_status"]
        if other_row["validation_status"] == "CONFIRMADO" or keep_row["validation_status"] == "CONFIRMADO":
            new_status = "CONFIRMADO"
        elif other_row["validation_status"] == "PROVAVEL" and new_status in ("CANDIDATO", "NAO_VERIFICADO"):
            new_status = "PROVAVEL"
        new_power = max(int(keep_row["decision_power"] or 0), int(other_row["decision_power"] or 0))
        conn.execute(
            """UPDATE decision_makers
               SET dedup_strong_key = ?, role_category = ?, role_title = ?,
                   validation_status = ?, decision_power = ?,
                   identity_confidence = MAX(identity_confidence, ?),
                   company_link_confidence = MAX(company_link_confidence, ?),
                   possible_duplicate_of = NULL, updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (
                merged_key, merged_role, merged_title,
                new_status, new_power, int(other_row["identity_confidence"] or 0),
                int(other_row["company_link_confidence"] or 0), keep_row["id"],
            ),
        )
        conn.execute("DELETE FROM decision_makers WHERE id = ? AND place_id = ?", (other_row["id"], place_id))
        conn.commit()
        return {"action": "merge", "kept_id": keep_row["id"], "removed_id": other_row["id"]}
    finally:
        conn.close()


def get_api_availability_summary(db_name, daily_quotas=None):
    """Retorna consumo diário e disponibilidade real das APIs sem expor chaves."""
    import os
    quotas = daily_quotas or {
        "serper": 80,
        "tavily": 30,
        "gemini_ai": 100,
        "brasilapi_cnpj": 120,
        "site_institucional": 120,
    }
    key_requirements = {
        "serper": bool((os.environ.get("SERPER_API_KEY") or "").strip()),
        "tavily": bool((os.environ.get("TAVILY_API_KEY") or "").strip()),
        "gemini_ai": bool((os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()),
        "brasilapi_cnpj": True,
        "site_institucional": True,
    }
    labels = {
        "serper": "Serper (Google Search)",
        "tavily": "Tavily (Fallback Web)",
        "gemini_ai": "Gemini AI (Cruzamento)",
        "brasilapi_cnpj": "BrasilAPI / QSA",
        "site_institucional": "Sites Institucionais",
    }
    conn = _connect(db_name)
    try:
        rows = conn.execute(
            """SELECT source, requests, errors, candidates
               FROM source_usage
               WHERE usage_date = date('now')"""
        ).fetchall()
        today_map = {r["source"]: dict(r) for r in rows}
    finally:
        conn.close()

    items = []
    for src in ("serper", "tavily", "gemini_ai", "brasilapi_cnpj", "site_institucional"):
        limit = int(quotas.get(src, 100))
        info = today_map.get(src, {})
        used = int(info.get("requests") or 0)
        errors = int(info.get("errors") or 0)
        has_key = key_requirements.get(src, True)
        remaining = max(0, limit - used)
        items.append({
            "source": src,
            "label": labels.get(src, src),
            "configured": has_key,
            "available": bool(has_key and remaining > 0),
            "today_requests": used,
            "daily_limit": limit,
            "remaining": remaining,
            "today_errors": errors,
        })
    return items


def get_lead_intelligence_snapshot(db_name, place_id, daily_quotas=None):
    """Monta snapshot completo da Inteligência Comercial B2B de um lead para UI e API."""
    conn = _connect(db_name)
    try:
        lead_row = conn.execute(
            """SELECT place_id, nome, nicho, cnpj, razao_social, porte, decisores_status,
                      do_not_contact, do_not_contact_reason, telefone, email, whatsapp_link
               FROM leads WHERE place_id = ?""",
            (place_id,),
        ).fetchone()
        if not lead_row:
            return None
        dms = [
            dict(r) for r in conn.execute(
                """SELECT * FROM decision_makers
                   WHERE place_id = ?
                   ORDER BY decision_power DESC, identity_confidence DESC, id ASC""",
                (place_id,),
            ).fetchall()
        ]
        contacts = [
            dict(r) for r in conn.execute(
                """SELECT c.*, dm.full_name AS decision_maker_name
                   FROM decision_maker_contacts c
                   LEFT JOIN decision_makers dm ON dm.id = c.decision_maker_id
                   WHERE c.place_id = ?
                   ORDER BY c.contact_confidence DESC, c.id ASC""",
                (place_id,),
            ).fetchall()
        ]
        evidences = [
            dict(r) for r in conn.execute(
                """SELECT * FROM decision_maker_evidence
                   WHERE place_id = ?
                   ORDER BY source_priority ASC, id DESC
                   LIMIT 60""",
                (place_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    direct = []
    professional_profiles = []
    institutional = []
    alternative = []
    for c in contacts:
        ctype = c.get("contact_type")
        crole = c.get("contact_role")
        dm_id = c.get("decision_maker_id")
        if ctype == "linkedin":
            professional_profiles.append(c)
        elif dm_id is not None and crole == "decisor" and ctype in ("email", "phone", "whatsapp") and not (
            ctype == "email" and is_institutional_email(c.get("contact_value"))
        ):
            direct.append(c)
        elif ctype in ("whatsapp", "phone") and dm_id is None and crole not in ("recepcao", "contabilidade", "institucional"):
            alternative.append(c)
        else:
            institutional.append(c)

    queue_info = get_enrichment_queue_status(db_name, place_id=place_id)
    return {
        "lead": dict(lead_row),
        "decision_makers": dms,
        "contacts_grouped": {
            "direct": direct,
            "professional_profiles": professional_profiles,
            "institutional": institutional,
            "alternative": alternative,
        },
        "evidences": evidences,
        "potential_duplicates": detect_potential_duplicate_dms(dms),
        "job": queue_info.get("lead_job"),
        "queue": {
            "pending": queue_info["pending"],
            "running": queue_info["running"],
            "is_active": queue_info["is_active"],
        },
        "api_usage": get_api_availability_summary(db_name, daily_quotas=daily_quotas),
    }


def _is_pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def acquire_di_worker_lock(db_name):
    """Garante no máximo 1 worker de Inteligência Comercial entre todos os processos."""
    lock_path = f"{os.path.abspath(str(db_name))}.di_worker.lock"
    my_pid = os.getpid()
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, json.dumps({"pid": my_pid, "ts": datetime.now(timezone.utc).isoformat()}).encode("utf-8"))
            finally:
                os.close(fd)
            return lock_path
        except FileExistsError:
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    meta = json.loads(f.read() or "{}")
                owner_pid = int(meta.get("pid") or 0)
            except Exception:
                owner_pid = 0
            if owner_pid and _is_pid_alive(owner_pid):
                return None
            # Lock órfão de processo encerrado abruptamente
            try:
                os.remove(lock_path)
            except OSError:
                return None
    return None


def release_di_worker_lock(lock_path):
    if not lock_path:
        return
    try:
        if os.path.exists(lock_path):
            with open(lock_path, "r", encoding="utf-8") as f:
                meta = json.loads(f.read() or "{}")
            if int(meta.get("pid") or 0) in (0, os.getpid()):
                os.remove(lock_path)
    except OSError:
        pass
