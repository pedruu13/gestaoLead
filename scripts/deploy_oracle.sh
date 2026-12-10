#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ ${1:-} =~ ^[0-9a-f]{40}$ ]]; then
    target=$1
elif [[ ${SSH_ORIGINAL_COMMAND:-} =~ ^gestaolead-deploy\ ([0-9a-f]{40})$ ]]; then
    target=${BASH_REMATCH[1]}
else
    echo 'Commit de deploy inválido.' >&2
    exit 2
fi

cd /home/ubuntu/gestaoLead
backup_dir=/home/ubuntu/gestaolead-private-backups
install -d -m 700 "$backup_dir"
exec 9>"$backup_dir/deploy.lock"
flock -w 240 9
git fetch --no-tags origin main
if [[ $(git rev-parse FETCH_HEAD) != "$target" ]]; then
    echo 'Deploy ignorado. O commit solicitado já saiu do topo de main.'
    exit 0
fi
previous=$(git rev-parse HEAD)
git merge-base --is-ancestor "$previous" "$target"

backup=$(mktemp "$backup_dir/pre-deploy-XXXXXXXX.db")
venv/bin/python - "$backup" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

source = Path("gestao_leads.db").resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(source, uri=True)) as src, closing(sqlite3.connect(sys.argv[1])) as dst:
    src.backup(dst, pages=128)
    if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("O backup falhou na verificação de integridade.")
    count = dst.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    print(f"Backup verificado: {Path(sys.argv[1]).name}, leads: {count}")
PY

requirements_changed=false
git diff --quiet "$previous" "$target" -- requirements.txt || requirements_changed=true
git switch --detach "$target"

rollback() {
    status=$?
    trap - ERR
    echo "Falha no deploy. Restaurando o código $previous." >&2
    git switch --detach "$previous" || exit "$status"
    if "$requirements_changed"; then
        venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt || true
    fi
    sudo -n systemctl restart gestaolead || true
    exit "$status"
}
trap rollback ERR

if "$requirements_changed"; then
    venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
    venv/bin/python -m playwright install chromium
fi
venv/bin/python -m pip check
sudo -n systemctl restart gestaolead

wait_for_app() {
    for attempt in {1..25}; do
        if systemctl is-active --quiet gestaolead &&
            curl -fsS --max-time 3 http://127.0.0.1:5000/health >/dev/null &&
            [[ $(curl -sS --max-time 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:5000/api/decision-intelligence/queue) == 401 ]]; then
            return 0
        fi
        sleep 2
    done
    return 1
}
wait_for_app

venv/bin/python - "$backup" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

live = Path("gestao_leads.db").resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(live, uri=True)) as db:
    db.execute("ATTACH DATABASE ? AS prior", (Path(sys.argv[1]).as_uri() + "?mode=ro",))
    missing = db.execute("SELECT place_id FROM prior.leads EXCEPT SELECT place_id FROM main.leads").fetchone()
    if missing is not None:
        raise SystemExit("O banco ativo perdeu um identificador de lead presente no backup.")
    print("Identificadores do backup preservados no banco ativo.")
PY
trap - ERR
echo "Deploy validado: $target"
