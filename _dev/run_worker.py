import json, subprocess, sys, os

WORKER = r"G:\OH-WorkSpace\sora\local-vector-memory\python\vector_memory.py"
HOME = r"C:\Users\Raison\.hanako"
DATA = os.path.join(HOME, "app-data", "local-vector-memory")
CONFIG = {
    "base_url": "http://127.0.0.1:1234/v1",
    "api_key": "",
    "model": "text-embedding-qwen3-embedding-0.6b",
    "dims": 1024,
    "batch_size": 32,
    "fts_candidates": 200,
    "vector_candidates": 80,
    "fusion": "minmax",
    "timeout_ms": 30000,
    "doc_sources": "studio,summary",
    "doc_candidates": 12,
}

def run(req, timeout=600):
    p = subprocess.run([sys.executable, WORKER], input=json.dumps(req, ensure_ascii=False).encode("utf-8"),
                       capture_output=True, timeout=timeout)
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    try:
        data = json.loads(out.split("\n")[-1]) if out else {"ok": False, "error": "no stdout"}
    except Exception as e:
        data = {"ok": False, "error": "bad json: %s / raw=%s" % (e, out[-300:])}
    return data, err

cmd = sys.argv[1] if len(sys.argv) > 1 else "docs"

req = {"cmd": cmd, "home": HOME, "agent": "sora", "data_dir": DATA, "config": CONFIG}
if cmd in ("docs", "backfill", "maintain"):
    req["limit"] = int(sys.argv[2]) if len(sys.argv) > 2 else 20
if cmd == "search":
    req["query"] = sys.argv[2] if len(sys.argv) > 2 else "鎻掍欢杩佺Щ"
    req["limit"] = int(sys.argv[3]) if len(sys.argv) > 3 else 8

data, err = run(req)
print("=== ok:", data.get("ok"))
print(json.dumps(data, ensure_ascii=False, indent=2)[:4000])
if err:
    print("=== stderr ===")
    print(err[:2000])

