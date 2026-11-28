#!/usr/bin/env python3
"""
Script de sanitização do banco de dados:
Remove qualquer resquício de localização (cidade, bairro, 'em ...') das mensagens de WhatsApp
salvas em leads.db e prospecting_preparation.db.
"""
import os
import sys
import json
import sqlite3
import re

def limpar_mencoes_localizacao(texto):
    if not texto or not isinstance(texto, str):
        return ""
    t = re.sub(r'\s+em\s+[A-Za-z0-9À-ÿ\s\-\.]{2,40}?(?=\s+ou\s+com|\?|\.|\!|,)', '', texto, flags=re.IGNORECASE)
    t = re.sub(r'\s+na\s+região(?:\s+de\s+[A-Za-z0-9À-ÿ\s\-\.]+)?', '', t, flags=re.IGNORECASE)
    t = re.sub(r'\s+no\s+bairro\s+[A-Za-z0-9À-ÿ\s\-\.]+', '', t, flags=re.IGNORECASE)
    # Remove também qualquer 'em [Cidade]' solto no fim da pergunta da etapa 1:
    t = re.sub(r'\s+em\s+[A-Za-z0-9À-ÿ\s\-\.]+\?', '?', t, flags=re.IGNORECASE)
    return re.sub(r'\s{2,}', ' ', t).strip()

def sanitizar_db(db_path):
    if not os.path.exists(db_path):
        print(f"Banco {db_path} não encontrado, pulando.")
        return 0

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Checar se tabela leads existe
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='leads'")
    if not cursor.fetchone():
        conn.close()
        return 0

    cursor.execute("SELECT place_id, nome, copy_texto, copies_pitch FROM leads")
    rows = cursor.fetchall()
    updated = 0

    for row in rows:
        place_id = row["place_id"]
        copy_texto = row["copy_texto"] or ""
        copies_raw = row["copies_pitch"] or ""

        changed = False
        new_copy_texto = copy_texto
        if " em " in copy_texto or "na região" in copy_texto or "no bairro" in copy_texto:
            new_copy_texto = limpar_mencoes_localizacao(copy_texto)
            changed = True

        new_copies_dict = {}
        if copies_raw:
            try:
                new_copies_dict = json.loads(copies_raw) if isinstance(copies_raw, str) else dict(copies_raw)
                for k, v in list(new_copies_dict.items()):
                    if isinstance(v, str) and (" em " in v or "na região" in v or "no bairro" in v):
                        new_copies_dict[k] = limpar_mencoes_localizacao(v)
                        changed = True
            except Exception:
                pass

        if changed:
            cursor.execute(
                "UPDATE leads SET copy_texto = ?, copies_pitch = ? WHERE place_id = ?",
                (new_copy_texto, json.dumps(new_copies_dict, ensure_ascii=False) if new_copies_dict else copies_raw, place_id)
            )
            updated += 1

    # Checar se tabela prospecting_preparation existe
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='prospecting_preparation'")
    if cursor.fetchone():
        cursor.execute("SELECT lead_id, mensagem_whatsapp, mensagem_etapa1, variacoes_etapa1, mensagem_etapa2 FROM prospecting_preparation")
        prep_rows = cursor.fetchall()
        for prow in prep_rows:
            lid = prow["lead_id"]
            m_wa = prow["mensagem_whatsapp"] or ""
            m_e1 = prow["mensagem_etapa1"] or ""
            m_e2 = prow["mensagem_etapa2"] or ""
            v_e1_raw = prow["variacoes_etapa1"] or ""
            
            p_changed = False
            if " em " in m_wa or "na região" in m_wa:
                m_wa = limpar_mencoes_localizacao(m_wa)
                p_changed = True
            if " em " in m_e1 or "na região" in m_e1:
                m_e1 = limpar_mencoes_localizacao(m_e1)
                p_changed = True
            if " em " in m_e2 or "na região" in m_e2:
                m_e2 = limpar_mencoes_localizacao(m_e2)
                p_changed = True
            
            v_e1 = []
            if v_e1_raw:
                try:
                    v_e1 = json.loads(v_e1_raw) if isinstance(v_e1_raw, str) else list(v_e1_raw)
                    v_e1 = [limpar_mencoes_localizacao(x) for x in v_e1]
                    p_changed = True
                except Exception:
                    pass

            if p_changed:
                cursor.execute(
                    """UPDATE prospecting_preparation 
                       SET mensagem_whatsapp = ?, mensagem_etapa1 = ?, variacoes_etapa1 = ?, mensagem_etapa2 = ? 
                       WHERE lead_id = ?""",
                    (m_wa, m_e1, json.dumps(v_e1, ensure_ascii=False) if v_e1 else v_e1_raw, m_e2, lid)
                )
                updated += 1

    conn.commit()
    conn.close()
    print(f"Banco {db_path} sanitizado com sucesso: {updated} registros atualizados.")
    return updated

if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "leads.db"
    sanitizar_db(db)
