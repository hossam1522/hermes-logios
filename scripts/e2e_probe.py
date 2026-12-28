"""Probe which local tier served each URL (static / local-render / local-render-raw).

Usage: python scripts/e2e_probe.py URL [URL ...]
Needs Hermes' python (the plugin imports agent.web_search_provider).
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:  # when run inside the Hermes runtime
    import agent.web_search_provider  # noqa: F401
except Exception:  # pragma: no cover
    sys.stderr.write("warning: agent.web_search_provider not importable; run with Hermes' python\n")
import provider as P  # noqa: E402

for u in sys.argv[1:]:
    t0 = time.time()
    doc = P._extract_one(u)
    meta = doc.get("metadata") or {}
    print(f"{round(time.time() - t0, 2)}s len={len(doc.get('content') or '')} "
          f"rescued_from={meta.get('rescued_from')} err={(doc.get('error') or '')[:70]} "
          f"head={(doc.get('content') or '')[:60]!r} :: {u}")
