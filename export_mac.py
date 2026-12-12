from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path
import json
import os
import shutil
import socket
import subprocess
import tarfile
from dbcheck import fingerprint

def git_revision(root):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
    head = git("rev-parse", "HEAD")
    if git("status", "--porcelain") or git("rev-parse", "origin/master") != head:
        raise RuntimeError("Commit and push project changes to origin/master before export")
    return head


def build_transfer(root, out, database, dump_client, *, client_env=None):
    if os.environ.get("MARKET_SIGNAL_DB_NAME") != database:
        raise RuntimeError("Fingerprint database and dump database must match")
    head = git_revision(root)
    if out.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("Keep private data outside the repository")
    out.mkdir()
    baseline = fingerprint()
    subprocess.run([*dump_client, "--protocol=TCP", "--host=127.0.0.1", "--port=3306",
                    "--single-transaction", "--quick", "--no-tablespaces", "--set-gtid-purged=OFF",
                    "--default-character-set=utf8mb4", "--hex-blob", "--skip-add-drop-table", "--no-autocommit",
                    "--result-file="+str(out/"quant.sql"), database, *baseline["tables"]], env=client_env, check=True)

    def keep(info):
        if "__pycache__" in Path(info.name).parts or info.name.endswith((".pyc",".pyo")):
            return None
        if not (info.isfile() or info.isdir()):
            raise ValueError("Inspect unexpected link/device: "+info.name)
        return info
    with tarfile.open(out/"data.tar.gz", "w:gz", dereference=False) as archive:
        archive.add(root/"data", arcname="data", filter=keep)
    if fingerprint() != baseline or git_revision(root) != head:
        raise RuntimeError("Source changed during export; identify writer and repeat the cutover")
    (out/"GIT_COMMIT").write_bytes((head+"\n").encode("ascii"))
    (out/"source.json").write_text(json.dumps(baseline,sort_keys=True), encoding="utf-8")
    def digest(path):
        with path.open("rb") as f:
            return file_digest(f,"sha256").hexdigest()
    (out/"SHA256SUMS").write_bytes("".join(digest(out/n)+"  "+n+"\n" for n in
                                         ("data.tar.gz","quant.sql","source.json","GIT_COMMIT")).encode("ascii"))
    print("Private transfer ready:",out)


def main():
    root = Path(__file__).resolve().parent
    with socket.socket() as probe:
        probe.settimeout(2)
        if probe.connect_ex(("127.0.0.1", 8767)) == 0:
            raise RuntimeError("Windows API is still listening on port 8767; stop project writers before the final export")
    from work.local_research_runtime import configure
    configure()
    cfg = json.loads((root/"config/database.json").read_text("utf-8"))
    if (cfg["database"], cfg["host"], cfg["port"]) != ("quant", "127.0.0.1", 3306):
        raise RuntimeError("Unexpected Windows source configuration")
    if [os.environ.get("MARKET_SIGNAL_DB_"+k) for k in ("NAME","HOST","PORT")] != ["quant","127.0.0.1","3306"]:
        raise RuntimeError("Effective database differs from the source configured for mysqldump")
    dump = shutil.which("mysqldump") or r"D:\MySQL\MySQL Server 8.0\bin\mysqldump.exe"
    out = root.parent / ("market-signal-transfer-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    build_transfer(root, out, "quant", [dump, "--login-path=ms_export"])


if __name__ == "__main__":
    import argparse
    argparse.ArgumentParser(description="Export data/ and MySQL with a Git revision. No config/ or application code.").parse_args()
    main()
