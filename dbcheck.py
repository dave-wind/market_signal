import hashlib
import json
import re
import subprocess
from datetime import timezone
from pymysql.cursors import SSCursor
from market_signal.research_db import connect_from_env


def name(text):
    if not re.fullmatch(r"[A-Za-z0-9_]+", text):
        raise ValueError("Unexpected SQL identifier")
    return "`" + text + "`"


def fingerprint():
    result = {"tables": {}, "pins": []}
    with connect_from_env(operation_timeout=300) as conn, conn.cursor() as cur:
        cur.execute("SET SESSION information_schema_stats_expiry=0")
        cur.execute("SELECT table_name, engine, auto_increment, table_collation "
                    "FROM information_schema.tables WHERE table_schema=DATABASE() ORDER BY table_name")
        tables = cur.fetchall()
        if not tables or any(not t.startswith("msr_v1_") or eng != "InnoDB" for t,eng,_,_ in tables):
            raise RuntimeError("Expected a dedicated project database of InnoDB tables")
        for catalog, field in (("routines","routine_schema"),("events","event_schema"),("triggers","trigger_schema")):
            cur.execute("SELECT COUNT(*) FROM information_schema."+catalog+" WHERE "+field+"=DATABASE()")
            if cur.fetchone()[0]:
                raise RuntimeError("Inspect extra database objects before export: "+catalog)
        for table, _, auto, collation in tables:
            cur.execute("SELECT column_name FROM information_schema.statistics WHERE table_schema=DATABASE() "
                        "AND table_name=%s AND index_name='PRIMARY' ORDER BY seq_in_index", (table,))
            pk = [name(row[0]) for row in cur.fetchall()]
            if not pk:
                raise RuntimeError("Missing primary key on " + table)
            digest = hashlib.sha256()
            count = 0
            with conn.cursor(SSCursor) as stream:
                stream.execute("SELECT * FROM " + name(table) + " ORDER BY " + ",".join(pk))
                for row in stream:
                    data = json.dumps(row, ensure_ascii=False, separators=(",",":"),
                                      default=lambda x: x.hex() if isinstance(x, bytes) else str(x)).encode()
                    digest.update(data + b"\n")
                    count += 1
            result["tables"][table] = [count, digest.hexdigest(), auto, collation]
        cur.execute("SELECT id,resource_key,payload_sha256,first_seen_at_utc FROM msr_v1_resource "
                    "WHERE id IN (9094,13715,13801,13807,14493,14537) ORDER BY id")
        result["pins"] = [[i,key,h,t.replace(tzinfo=timezone.utc).isoformat()] for i,key,h,t in cur.fetchall()]
    return result


def verify_bundle(directory):
    expected = {"quant.sql", "source.json"}
    if (directory/"GIT_COMMIT").exists():
        expected.update({"data.tar.gz","GIT_COMMIT"})
    else:
        expected.add("project.tar.gz")
    for line in (directory/"SHA256SUMS").read_text("ascii").splitlines():
        digest, _, filename = line.partition("  ")
        if filename not in expected or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Unexpected transfer manifest entry")
        with (directory/filename).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                raise ValueError("Transfer file changed: " + filename)
        expected.remove(filename)
    if expected:
        raise ValueError("Incomplete transfer manifest")


def verify_checkout(directory,root):
    """Require the exact recorded source for data-only bundles."""
    if not (directory/"GIT_COMMIT").exists():
        return
    revision=(directory/"GIT_COMMIT").read_text("ascii").strip()
    actual=subprocess.check_output(["git","-C",str(root),"rev-parse","HEAD"],text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}",revision) or revision!=actual:
        raise ValueError("Git checkout differs from the source recorded in GIT_COMMIT")


def check_mac_target(sql, *, use_empty=False):
    """Only reuse an explicitly selected, empty, compatible Mac schema."""
    collation = sql("SELECT DEFAULT_COLLATION_NAME FROM information_schema.schemata "
                    "WHERE schema_name='quantmac'")
    if not use_empty:
        if collation:
            raise ValueError("Existing quantmac database detected")
        return
    if collation != "utf8mb4_0900_ai_ci":
        raise ValueError("Expected an existing quantmac with utf8mb4_0900_ai_ci")
    for catalog, field in (("tables", "table_schema"), ("routines", "routine_schema"),
                           ("events", "event_schema"), ("triggers", "trigger_schema")):
        if sql(f"SELECT COUNT(*) FROM information_schema.{catalog} WHERE {field}='quantmac'") != "0":
            raise ValueError(f"Cannot reuse quantmac with existing {catalog}")


def import_snapshot(directory, database, mysql_client, *, client_env=None):
    """Load an already verified bundle into an empty dedicated database."""
    name(database)
    if database.casefold() == "quant":
        raise ValueError("Import requires an empty dedicated destination database")
    count = subprocess.run([*mysql_client, "-N", "-B", "-e",
                            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()", database],
                           env=client_env, check=True, capture_output=True, text=True).stdout.strip()
    # The database argument checks that the chosen database already exists.
    if count != "0":
        raise ValueError("Import requires an empty dedicated destination database")
    with (directory/"quant.sql").open("rb") as stream:
        subprocess.run([*mysql_client, database], env=client_env, stdin=stream, check=True)


def verify_restore(directory):
    expected = json.loads((directory/"source.json").read_text("utf-8"))
    actual = fingerprint()
    if expected != actual:
        differences = [k for k in expected["tables"].keys() | actual["tables"].keys()
                       if expected["tables"].get(k) != actual["tables"].get(k)]
        raise ValueError(f"Restored tables differ: {sorted(differences)}. Historical pins match: {expected['pins'] == actual['pins']}")
    return actual


if __name__ == "__main__":
    print(json.dumps(fingerprint(), ensure_ascii=True, sort_keys=True))
