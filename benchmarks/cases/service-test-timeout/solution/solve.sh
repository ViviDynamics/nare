python3 -I - <<'PYEOF'
from pathlib import Path
p = Path("preview.py")
s = p.read_text().replace("from functools", "from threading import Thread\nfrom functools")
s = s.replace("    try:", "    worker = Thread(target=server.serve_forever)\n    worker.start()\n    try:")
p.write_text(s.replace("        server.server_close()", "        server.shutdown()\n        worker.join()\n        server.server_close()"))
PYEOF
