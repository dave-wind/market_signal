#!/bin/bash
set -euo pipefail
umask 077
APP="$(cd "$(dirname "$0")/.." && pwd)"
BUNDLE="${1:?Usage: bash scripts/restore_mac_db.sh /absolute/path/to/transfer [--use-empty-quantmac]}"
if [[ $# -gt 2 || ( $# -eq 2 && "$2" != "--use-empty-quantmac" ) ]]; then
    echo "Expected a bundle and optionally --use-empty-quantmac" >&2
    exit 2
fi
BUNDLE="$(cd "$BUNDLE" && pwd)"
PRIVATE="$HOME/.config/market-signal"
export APP BUNDLE PRIVATE
cd "$APP"
test "$(uname -s)" = Darwin || { echo "Run on the target Mac"; exit 1; }
PYTHON="${MARKET_SIGNAL_PYTHON:-.venv/bin/python}"
test -x "$PYTHON"
test -f dbcheck.py
test ! -e config/database.json
test ! -e config/database.json.new
mkdir -p "$PRIVATE"
chmod 700 "$PRIVATE"
"$PYTHON" - "${2:-}" <<'PY'
import json,os,secrets,subprocess
from pathlib import Path
from dbcheck import import_snapshot, verify_bundle, verify_restore, verify_checkout, check_mac_target
import sys
bundle=Path(os.environ["BUNDLE"])
verify_bundle(bundle)
verify_checkout(bundle,Path.cwd())
if (bundle/"GIT_COMMIT").exists() and not Path("data/archives/resources").is_dir():
    raise SystemExit("Extract data.tar.gz at the project root before restoring MySQL")
secret=Path(os.environ["PRIVATE"])/"db-password"
client=["mysql","--login-path=ms_admin","--protocol=TCP","--host=127.0.0.1","--port=3306",
        "--default-character-set=utf8mb4"]
def sql(statement):
    return subprocess.run([*client,"-N","-B"],input=statement,text=True,stdout=subprocess.PIPE,check=True).stdout.strip()
if secret.exists() or sql("SELECT COUNT(*) FROM mysql.user WHERE User='msr_mac';")!="0":
    raise SystemExit("Existing service user or password detected; inspect before continuing")
use_empty = sys.argv[1] == "--use-empty-quantmac"
check_mac_target(sql, use_empty=use_empty)
password=secrets.token_hex(32) + "Aa9!"
with secret.open("x") as f: f.write(password+"\n")
secret.chmod(0o600)
if not use_empty:
    sql("CREATE DATABASE quantmac CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;")
sql("CREATE USER 'msr_mac'@'127.0.0.1' IDENTIFIED BY '"+password+"';")
sql("GRANT ALL PRIVILEGES ON `quantmac`.* TO 'msr_mac'@'127.0.0.1';")
import_snapshot(bundle, "quantmac", client)
os.environ.update(MARKET_SIGNAL_DB_NAME="quantmac", MARKET_SIGNAL_DB_HOST="127.0.0.1",
                  MARKET_SIGNAL_DB_PORT="3306", MARKET_SIGNAL_DB_USER="msr_mac",
                  MARKET_SIGNAL_DB_PASSWORD=password)
from market_signal import db_schema,db_migration
from market_signal.research_db import connect_from_env
with connect_from_env() as conn,conn.cursor() as cur:
    db_schema.verify(cur,db_schema.catalog())
    db_migration.verify_relations(conn)
actual=verify_restore(bundle)
path=Path("config/database.json.new")
with path.open("x",encoding="utf-8") as f:
    json.dump(dict(host="127.0.0.1",port=3306,database="quantmac",user="msr_mac"),f,indent=2)
path.replace("config/database.json")
print("Verified tables:",len(actual["tables"]),"historical pins:",len(actual["pins"]))
PY
