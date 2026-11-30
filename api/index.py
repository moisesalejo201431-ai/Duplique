import random
import time
from typing import Any, Dict
from flask import Flask, jsonify, request, send_from_directory

try:
    from flask_cors import CORS
    HAS_CORS = True
except ImportError:
    CORS = None
    HAS_CORS = False

from cpm1_web_engine import run_web_bulk_clone

app = Flask(__name__, static_folder="..", static_url_path="")

if HAS_CORS and CORS is not None:
    CORS(app)


@app.route("/")
def serve_index():
    return send_from_directory("..", "index.html")


@app.route("/api/health", methods=["GET"])
def health() -> Any:
    return jsonify({"ok": True, "service": "cpm1-bulk-clone-web"})


@app.route("/api/clone", methods=["POST"])
def clone_endpoint() -> Any:
    data: Dict[str, Any] = request.get_json(silent=True) or {}

    email = str(data.get("email", "")).strip()
    password = str(data.get("password", "")).strip()

    try:
        count = int(data.get("count", 1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Cantidad inválida"}), 400

    if not email or not password:
        return jsonify({"ok": False, "error": "Correo y contraseña requeridos"}), 400

    if count < 1 or count > 25:
        return jsonify({"ok": False, "error": "La cantidad debe estar entre 1 y 25"}), 400

    try:
        result = run_web_bulk_clone(email=email, password=password, count=count)
        return jsonify({"ok": True, "result": result})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.errorhandler(404)
def not_found(_err):
    return send_from_directory("..", "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
  
