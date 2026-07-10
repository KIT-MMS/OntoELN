import os
import json
import threading
import time
import glob
import configparser
from datetime import datetime

from flask import Flask, request, jsonify, render_template, Response
from werkzeug.utils import secure_filename

from converter import convert_ttl_to_kadi

# ---- Config ----
BASE_DIR = os.path.dirname(__file__)
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXT = {
    ".ttl", ".turtle",           # Turtle
    ".owl", ".rdf", ".xml",      # RDF/XML
    ".nt",                       # N-Triples
    ".n3",                       # Notation3
    ".jsonld",                   # JSON-LD
    ".trig",                     # TriG
    ".nq", ".nquads",            # N-Quads
}
MAX_FILES = 5  # keep only 5 uploaded files

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["UPLOAD_DIR"] = UPLOAD_DIR
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB

# ---- Simple global progress (single job) ----
progress_state = {
    "status": "idle",        # idle | running | done | error
    "progress": 0,           # 0..100
    "message": "Idle",
    "result": None,          # result dict from converter
    "started_at": None,
    "finished_at": None,
}

def _reset_progress():
    progress_state.update({
        "status": "idle",
        "progress": 0,
        "message": "Idle",
        "result": None,
        "started_at": None,
        "finished_at": None,
    })

def _update_progress(pct: int, msg: str, status: str = None, result: dict = None):
    progress_state["progress"] = max(0, min(100, int(pct)))
    progress_state["message"] = msg
    if status:
        progress_state["status"] = status
    if result is not None:
        progress_state["result"] = result
    if progress_state["status"] == "running" and progress_state["started_at"] is None:
        progress_state["started_at"] = datetime.utcnow().isoformat()
    if progress_state["status"] in ("done", "error") and progress_state["finished_at"] is None:
        progress_state["finished_at"] = datetime.utcnow().isoformat()

# ---- Helpers ----
def _rotate_files():
    """Ensure only MAX_FILES ontology files are kept (delete oldest)."""
    all_files = []
    for ext in ALLOWED_EXT:
        all_files.extend(glob.glob(os.path.join(app.config["UPLOAD_DIR"], f"*{ext}")))
    if len(all_files) > MAX_FILES:
        all_files.sort(key=os.path.getmtime)  # oldest first
        for f in all_files[:-MAX_FILES]:
            os.remove(f)

def _list_ontology_files():
    files = [
        f for f in os.listdir(app.config["UPLOAD_DIR"])
        if os.path.splitext(f)[1].lower() in ALLOWED_EXT
    ]
    files.sort()
    return files

# ---- Routes ----
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/files", methods=["GET"])
def list_files():
    return jsonify(_list_ontology_files())

@app.route("/instances", methods=["GET"])
def list_instances():
    """Read all Kadi4Mat instances from ~/.kadiconfig and return them ordered
    with the default instance first."""
    config_path = os.path.expanduser("~/.kadiconfig")
    if not os.path.exists(config_path):
        return jsonify({"instances": [], "default": None,
                        "warning": ".kadiconfig not found in home directory"})

    cfg = configparser.ConfigParser()
    cfg.read(config_path)

    default_inst = cfg.get("global", "default", fallback=None)
    # All sections except [global] are instance names
    instances = [s for s in cfg.sections() if s.lower() != "global"]

    # Put the default instance first
    if default_inst and default_inst in instances:
        instances.remove(default_inst)
        instances.insert(0, default_inst)

    return jsonify({"instances": instances, "default": default_inst})

@app.route("/upload", methods=["POST"])
def upload():
    if "file" not in request.files:
        return jsonify({"error": "No file part"}), 400
    f = request.files["file"]
    if not f or f.filename == "":
        return jsonify({"error": "Empty filename"}), 400
    _, ext = os.path.splitext(f.filename)
    if ext.lower() not in ALLOWED_EXT:
        allowed = ", ".join(sorted(ALLOWED_EXT))
        return jsonify({"error": f"Unsupported format. Allowed extensions: {allowed}"}), 400

    filename = secure_filename(f.filename)
    path = os.path.join(app.config["UPLOAD_DIR"], filename)
    f.save(path)

    _rotate_files()
    return jsonify({"filename": filename, "files": _list_ontology_files()})

@app.route("/convert", methods=["POST"])
def convert():
    data = request.get_json() or {}
    filename = data.get("filename")
    kadi_instance = data.get("kadi_instance", "demo_instance")

    if not filename:
        return jsonify({"error": "No filename provided"}), 400
    path = os.path.join(app.config["UPLOAD_DIR"], secure_filename(filename))
    if not os.path.exists(path):
        return jsonify({"error": "File not found"}), 404

    if progress_state["status"] == "running":
        return jsonify({"error": "A conversion is already running"}), 409

    _reset_progress()
    progress_state["status"] = "running"
    progress_state["message"] = "Starting conversion"

    def worker():
        try:
            def cb(pct, msg):
                _update_progress(pct, msg, status="running")
            result = convert_ttl_to_kadi(path, kadi_instance=kadi_instance, progress_callback=cb)
            _update_progress(100, "Conversion complete", status="done", result=result)
        except Exception as e:
            _update_progress(0, f"Conversion failed: {e}", status="error")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"message": "Conversion started"}), 202

@app.route("/progress")
def progress():
    def event_stream():
        while True:
            payload = {
                "status": progress_state["status"],
                "progress": progress_state["progress"],
                "message": progress_state["message"],
                "result": progress_state["result"]
            }
            yield "data: " + json.dumps(payload) + "\n\n"
            if progress_state["status"] in ("done", "error"):
                break
            time.sleep(0.8)
    return Response(event_stream(), mimetype="text/event-stream")

if __name__ == "__main__":
    app.run(debug=True, threaded=True)