import random
import time
from typing import Any, Dict
from flask import Flask, jsonify, request, Response

try:
    from flask_cors import CORS
    HAS_CORS = True
except ImportError:
    CORS = None
    HAS_CORS = False

from cpm1_web_engine import run_web_bulk_clone_with_check

app = Flask(__name__)
if HAS_CORS and CORS is not None:
    CORS(app)

JOBS: Dict[str, Dict[str, Any]] = {}


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "platform": "vercel-cpm1-routes"})


@app.route("/api/bulkclone", methods=["POST"])
def api_bulkclone():
    body = request.get_json(silent=True) or {}
    src_email = (body.get("email") or "").strip()
    src_password = (body.get("password") or "").strip()
    try:
        count = int(body.get("count") or 0)
    except Exception:
        count = 0

    if not src_email or "@" not in src_email or "." not in src_email.split("@")[-1]:
        return jsonify({"ok": False, "error": "La cuenta origen no funciona: correo inválido."}), 400
    if len(src_password) < 6:
        return jsonify({"ok": False, "error": "La cuenta origen no funciona: contraseña inválida."}), 400
    if count < 1:
        return jsonify({"ok": False, "error": "Ingresa un número de duplicaciones válido."}), 400

    res = run_web_bulk_clone_with_check(src_email, src_password, count)
    if not res.get("ok"):
        return jsonify({"ok": False, "error": res.get("error", "La cuenta origen no funciona.")}), 400

    job_id = f"job_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    JOBS[job_id] = {
        "filename": res["filename"],
        "content": res["file_content"],
    }
    res["job_id"] = job_id
    return jsonify(res)


@app.route("/api/download/<job_id>")
def api_download(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Archivo no encontrado."}), 404
    return Response(
        job["content"],
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{job["filename"]}"'},
    )
