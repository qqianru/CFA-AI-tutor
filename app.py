"""
app.py — Render deployment of the Phase 26e panel review server.

Differences from dataset/build/26d_serve_review.py (the local-dev original):
- Reads DATA_DIR + DECISIONS_DIR from env vars (defaults to local C: paths).
- HTTP Basic Auth on every route (REVIEW_PASSWORD env var).
- Reviewer's HTTP-Basic username is recorded on each decision.
- /admin/seed endpoint accepts a zip upload of dataset/ (ADMIN_PASSWORD env var).
- Binds 0.0.0.0:$PORT, no webbrowser.open.

Local dev: `python app.py` with no env vars points at C:/CFA_KG/CFA_CDM/dataset
and writes decisions to dataset/panel_review/26d_review/.

Render: gunicorn runs `app:app`. Persistent disk mounted at /var/data; set
DATA_DIR=/var/data/dataset, DECISIONS_DIR=/var/data/decisions.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import tempfile
import zipfile
from collections import Counter, defaultdict
from functools import wraps
from pathlib import Path

from flask import Flask, Response, jsonify, render_template_string, request, send_file

# ---------- paths (env-overridable) ---------------------------------------

DATASET = Path(os.environ.get("DATA_DIR", "C:/CFA_KG/CFA_CDM/dataset"))
KCS_PATH = DATASET / "kcs" / "kcs.json"
LOS_PATH = DATASET / "los" / "los_schweser_2024_l1.json"
STEPS_PATH = DATASET / "step_traces" / "fi.jsonl"
PREREQ_PATH = DATASET / "kcs" / "_prereq_cues_mapped.json"
MALG_PATH = DATASET / "malgorithms" / "malgorithms.json"
ITEM_PATHS = [
    DATASET / "items" / "fixed_income" / "items.jsonl",
    DATASET / "items" / "fixed_income" / "items_cfai_2022_fi.jsonl",
]

FLAG_PATH_26B = DATASET / "panel_review" / "26b_full" / "flag_queue.json"
FLAG_PATH_SMOKE = DATASET / "panel_review" / "26a_smoke_v2" / "flag_queue.json"
KG_PATH = DATASET / "panel_review" / "knowledge_graph.html"

REVIEW_DIR = Path(os.environ.get("DECISIONS_DIR",
                                  str(DATASET / "panel_review" / "26d_review")))
DECISIONS_PATH = REVIEW_DIR / "review_decisions.json"

REVIEW_PASSWORD = os.environ.get("REVIEW_PASSWORD")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")


# ---------- auth ----------------------------------------------------------

def _check_auth(header_val: str | None, expected: str | None) -> tuple[bool, str]:
    """Validate a Basic-Auth header against `expected` password. Returns (ok, username)."""
    if not expected:
        return True, "local"  # auth disabled (local dev)
    if not header_val or not header_val.startswith("Basic "):
        return False, ""
    try:
        decoded = base64.b64decode(header_val[6:]).decode("utf-8")
        user, _, pw = decoded.partition(":")
    except Exception:
        return False, ""
    if pw != expected:
        return False, ""
    return True, (user.strip() or "anon")


def require_auth(expected_env: str):
    """Decorator: require HTTP Basic Auth against the env var named `expected_env`."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            expected = os.environ.get(expected_env)
            ok, user = _check_auth(request.headers.get("Authorization"), expected)
            if not ok:
                realm = "CFA Panel Review" if expected_env == "REVIEW_PASSWORD" else "Admin"
                return Response(
                    "Authentication required.",
                    status=401,
                    headers={"WWW-Authenticate": f'Basic realm="{realm}"'},
                )
            request.reviewer = user  # stash for handlers
            return fn(*args, **kwargs)
        return wrapper
    return deco


# ---------- data loaders --------------------------------------------------

def load_jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_items_by_id() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in ITEM_PATHS:
        if not p.exists():
            continue
        for it in load_jsonl(p):
            iid = it.get("id") or it.get("item_id")
            if iid:
                out[iid] = it
    return out


def load_flag_queue() -> tuple[list[dict], str]:
    if FLAG_PATH_26B.exists():
        return json.loads(FLAG_PATH_26B.read_text(encoding="utf-8")), "26b_full"
    if FLAG_PATH_SMOKE.exists():
        return json.loads(FLAG_PATH_SMOKE.read_text(encoding="utf-8")), "26a_smoke_v2 (FALLBACK)"
    return [], "none"


def load_decisions() -> dict:
    if DECISIONS_PATH.exists():
        return json.loads(DECISIONS_PATH.read_text(encoding="utf-8"))
    return {}


def save_decisions(d: dict) -> None:
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DECISIONS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(DECISIONS_PATH)


def decision_key(artifact_type: str, artifact_id: str) -> str:
    return f"{artifact_type}::{artifact_id}"


def data_ready() -> bool:
    return KCS_PATH.exists() and LOS_PATH.exists() and STEPS_PATH.exists()


# ---------- tree builder --------------------------------------------------

def build_tree(flags: list[dict], decisions: dict) -> dict:
    kcs = json.loads(KCS_PATH.read_text(encoding="utf-8"))
    los_list = json.loads(LOS_PATH.read_text(encoding="utf-8"))
    steps = load_jsonl(STEPS_PATH)

    flag_by_key: dict[tuple[str, str], dict] = {
        (f["artifact_type"], f["artifact_id"]): f for f in flags
    }

    step_count_by_kc: dict[str, int] = defaultdict(int)
    flagged_step_ids_by_kc: dict[str, list[str]] = defaultdict(list)
    for trace in steps:
        for st in trace.get("steps", []) or []:
            kc = st.get("kc_id")
            if not kc:
                continue
            step_count_by_kc[kc] += 1
            aid = f"{trace['item_id']}#step{st['step']}"
            if ("step_trace", aid) in flag_by_key:
                flagged_step_ids_by_kc[kc].append(aid)

    los_by_module: dict[str, list[dict]] = defaultdict(list)
    for l in los_list:
        if l.get("topic") == "FI":
            los_by_module[l["module_code"]].append(l)
    for mod in los_by_module:
        los_by_module[mod].sort(key=lambda x: x["los_id"])

    kcs_by_los: dict[str, list[dict]] = defaultdict(list)
    for kc in kcs:
        kcs_by_los[kc["los_anchor"]].append(kc)
    for los in kcs_by_los:
        kcs_by_los[los].sort(key=lambda x: x["id"])

    def decision_outcome(at: str, aid: str) -> str | None:
        d = decisions.get(decision_key(at, aid))
        return d["outcome"] if d else None

    def kc_node(kc: dict) -> dict:
        kc_id = kc["id"]
        flag = flag_by_key.get(("kc", kc_id))
        flagged_steps = flagged_step_ids_by_kc.get(kc_id, [])
        return {
            "kind": "kc",
            "id": kc_id,
            "name": kc["name"],
            "kc_type": kc["kc_type"],
            "step_count": step_count_by_kc.get(kc_id, 0),
            "flag_priority": flag["priority"] if flag else None,
            "decision": decision_outcome("kc", kc_id),
            "flagged_step_count": len(flagged_steps),
            "flagged_step_ids": flagged_steps,
        }

    def los_node(l: dict) -> dict:
        los_id = l["los_id"]
        kc_nodes = [kc_node(k) for k in kcs_by_los.get(los_id, [])]
        flagged = sum(1 for k in kc_nodes if k["flag_priority"])
        decided = sum(1 for k in kc_nodes if k["decision"])
        return {
            "kind": "los",
            "id": los_id,
            "title": l["text"][:90],
            "bloom": l.get("bloom_level"),
            "n_kcs": len(kc_nodes),
            "n_flagged_kcs": flagged,
            "n_decided_kcs": decided,
            "children": kc_nodes,
        }

    def reading_node(module_code: str) -> dict:
        los_nodes = [los_node(l) for l in los_by_module.get(module_code, [])]
        n_kcs = sum(n["n_kcs"] for n in los_nodes)
        n_flagged = sum(n["n_flagged_kcs"] for n in los_nodes)
        title = los_by_module[module_code][0]["module_title"] if module_code in los_by_module else ""
        return {
            "kind": "reading",
            "id": module_code,
            "title": title,
            "n_kcs": n_kcs,
            "n_flagged_kcs": n_flagged,
            "children": los_nodes,
        }

    readings = sorted(los_by_module.keys(), key=lambda m: int(m[1:]))
    reading_nodes = [reading_node(r) for r in readings]
    total_flagged = sum(r["n_flagged_kcs"] for r in reading_nodes)

    return {
        "kind": "topic",
        "id": "FI",
        "title": "Fixed Income",
        "n_kcs": sum(r["n_kcs"] for r in reading_nodes),
        "n_flagged_kcs": total_flagged,
        "children": reading_nodes,
    }


def progress_summary(flags: list[dict], decisions: dict) -> dict:
    by_outcome = Counter()
    for d in decisions.values():
        by_outcome[d["outcome"]] += 1
    by_priority = Counter(f["priority"] for f in flags)
    n_flags = len(flags)
    n_decided = len(decisions)
    return {
        "total_flags": n_flags,
        "decided": n_decided,
        "todo": n_flags - n_decided,
        "by_outcome": dict(by_outcome),
        "by_priority": dict(by_priority),
    }


# ---------- Flask app -----------------------------------------------------

app = Flask(__name__)


@app.route("/")
@require_auth("REVIEW_PASSWORD")
def index():
    if not data_ready():
        return Response(NO_DATA_HTML, mimetype="text/html"), 503
    _, source = load_flag_queue()
    return render_template_string(INDEX_HTML, flag_source=source)


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "data_ready": data_ready()})


@app.route("/api/tree")
@require_auth("REVIEW_PASSWORD")
def api_tree():
    flags, _ = load_flag_queue()
    decisions = load_decisions()
    return jsonify(build_tree(flags, decisions))


@app.route("/api/flag/<artifact_type>/<artifact_id>")
@require_auth("REVIEW_PASSWORD")
def api_flag(artifact_type: str, artifact_id: str):
    flags, _ = load_flag_queue()
    f = next((x for x in flags
              if x["artifact_type"] == artifact_type and x["artifact_id"] == artifact_id),
             None)
    if not f:
        return jsonify({"error": "not_found"}), 404
    decisions = load_decisions()
    f = dict(f)
    f["decision"] = decisions.get(decision_key(artifact_type, artifact_id))
    return jsonify(f)


@app.route("/api/kc/<kc_id>")
@require_auth("REVIEW_PASSWORD")
def api_kc(kc_id: str):
    kcs = json.loads(KCS_PATH.read_text(encoding="utf-8"))
    kc = next((k for k in kcs if k["id"] == kc_id), None)
    if not kc:
        return jsonify({"error": "not_found"}), 404

    flags, _ = load_flag_queue()
    flag = next((x for x in flags
                 if x["artifact_type"] == "kc" and x["artifact_id"] == kc_id),
                None)
    decisions = load_decisions()
    decision = decisions.get(decision_key("kc", kc_id))

    steps = load_jsonl(STEPS_PATH)
    items_by_id = load_items_by_id()
    exercising = []
    for trace in steps:
        for st in trace.get("steps", []) or []:
            if st.get("kc_id") == kc_id:
                aid = f"{trace['item_id']}#step{st['step']}"
                step_flag = next((f for f in flags
                                  if f["artifact_type"] == "step_trace"
                                  and f["artifact_id"] == aid), None)
                item = items_by_id.get(trace["item_id"], {})
                exercising.append({
                    "item_id": trace["item_id"],
                    "step_num": st["step"],
                    "step_id": aid,
                    "description": st["description"][:200],
                    "confidence": st.get("confidence"),
                    "flag_priority": step_flag["priority"] if step_flag else None,
                    "item_stem": item.get("stem", ""),
                    "item_correct": item.get("correct", ""),
                    "item_choices": item.get("choices", []),
                })

    prereqs = json.loads(PREREQ_PATH.read_text(encoding="utf-8"))
    incoming = []
    outgoing = []
    for e in prereqs:
        if not (e.get("prereq_kc_id") and e.get("dependent_kc_id")):
            continue
        aid = f"cue-{e.get('cue_index', '?')}"
        edge_flag = next((f for f in flags
                          if f["artifact_type"] == "prereq_edge"
                          and f["artifact_id"] == aid), None)
        rec = {
            "id": aid,
            "cue_phrase": e["cue_phrase"][:160],
            "dependent_kc_id": e["dependent_kc_id"],
            "prereq_kc_id": e["prereq_kc_id"],
            "confidence": e.get("confidence"),
            "flag_priority": edge_flag["priority"] if edge_flag else None,
        }
        if e["dependent_kc_id"] == kc_id:
            incoming.append(rec)
        if e["prereq_kc_id"] == kc_id:
            outgoing.append(rec)

    return jsonify({
        "kc": kc,
        "flag": flag,
        "decision": decision,
        "exercising_steps": exercising,
        "prereq_incoming": incoming,
        "prereq_outgoing": outgoing,
    })


@app.route("/api/decision", methods=["POST"])
@require_auth("REVIEW_PASSWORD")
def api_decision():
    data = request.get_json() or {}
    at = data.get("artifact_type")
    aid = data.get("artifact_id")
    outcome = data.get("outcome")
    notes = data.get("notes", "")
    if not (at and aid and outcome):
        return jsonify({"error": "missing fields"}), 400
    valid = {"accept_fix", "reject", "route_hongfei", "defer"}
    if outcome not in valid:
        return jsonify({"error": f"outcome must be one of {sorted(valid)}"}), 400

    decisions = load_decisions()
    decisions[decision_key(at, aid)] = {
        "artifact_type": at,
        "artifact_id": aid,
        "outcome": outcome,
        "notes": notes,
        "reviewer": getattr(request, "reviewer", "local"),
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
    }
    save_decisions(decisions)
    return jsonify({"ok": True, "count": len(decisions)})


@app.route("/api/decision/<artifact_type>/<artifact_id>", methods=["DELETE"])
@require_auth("REVIEW_PASSWORD")
def api_decision_delete(artifact_type: str, artifact_id: str):
    decisions = load_decisions()
    decisions.pop(decision_key(artifact_type, artifact_id), None)
    save_decisions(decisions)
    return jsonify({"ok": True, "count": len(decisions)})


@app.route("/api/progress")
@require_auth("REVIEW_PASSWORD")
def api_progress():
    flags, source = load_flag_queue()
    decisions = load_decisions()
    return jsonify({
        "source": source,
        **progress_summary(flags, decisions),
    })


@app.route("/knowledge-graph")
@require_auth("REVIEW_PASSWORD")
def knowledge_graph():
    if not KG_PATH.exists():
        return "knowledge_graph.html not found in DATA_DIR", 404
    return send_file(KG_PATH)


@app.route("/api/flag-queue")
@require_auth("REVIEW_PASSWORD")
def api_flag_queue():
    flags, _ = load_flag_queue()
    decisions = load_decisions()
    out = []
    for f in flags:
        d = decisions.get(decision_key(f["artifact_type"], f["artifact_id"]))
        item = {
            "artifact_type": f["artifact_type"],
            "artifact_id": f["artifact_id"],
            "priority": f["priority"],
            "flag_reasons": f["flag_reasons"],
            "context_name": (f.get("context") or {}).get("name")
                or (f.get("context") or {}).get("description", "")[:80]
                or f["artifact_id"],
            "decision_outcome": d["outcome"] if d else None,
        }
        out.append(item)
    prio_order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda x: (x["decision_outcome"] is not None,
                             prio_order.get(x["priority"], 9)))
    return jsonify(out)


@app.route("/admin/seed", methods=["POST"])
@require_auth("ADMIN_PASSWORD")
def admin_seed():
    """Accept a zip upload and extract it into DATA_DIR.

    The zip's top-level entries should match the dataset/ layout (e.g.
    kcs/kcs.json, los/los_schweser_2024_l1.json, ...). Existing files are
    overwritten; the disk is NOT wiped first.
    """
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "send the zip as form field 'file'"}), 400
    DATASET.mkdir(parents=True, exist_ok=True)
    written = 0
    with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
        f.save(tmp.name)
        tmp_path = tmp.name
    try:
        with zipfile.ZipFile(tmp_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                # Reject path-traversal
                if ".." in Path(info.filename).parts or Path(info.filename).is_absolute():
                    continue
                dest = DATASET / info.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    out.write(src.read())
                written += 1
    finally:
        os.unlink(tmp_path)
    return jsonify({"ok": True, "files_written": written, "data_dir": str(DATASET)})


# ---------- HTML templates ------------------------------------------------

NO_DATA_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Waiting for data</title>
<style>body{font:14px -apple-system,sans-serif;max-width:42em;margin:4em auto;color:#333;padding:0 1em}
code{background:#f3f1ec;padding:.1em .3em;border-radius:3px}</style></head>
<body><h1>Dataset not uploaded yet</h1>
<p>The server is up but <code>DATA_DIR</code> is empty. Run <code>seed_render.py</code>
locally to upload the dataset zip to <code>/admin/seed</code>.</p>
</body></html>"""

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>CFA L1 FI — Panel Review</title>
<style>
  :root {
    --bg: #fafaf7;
    --fg: #1a1a1a;
    --muted: #6b6b6b;
    --border: #d8d6d0;
    --hi-red: #d64545;
    --hi-orange: #e08b3f;
    --hi-yellow: #d4af37;
    --hi-green: #5b8c5a;
    --hi-blue: #4a6fa5;
    --hi-purple: #7a5b8c;
    --accent: #3b4252;
    --row-hover: #eef0e7;
    --row-sel: #d8e0c9;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; }
  body { font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: var(--bg); color: var(--fg); }
  header {
    display: flex; align-items: center; gap: 1em;
    padding: .55em 1em; border-bottom: 1px solid var(--border);
    background: #fff;
  }
  header h1 { font-size: 14px; margin: 0; font-weight: 600; }
  header .stat { font-size: 12px; color: var(--muted); }
  header .stat b { color: var(--fg); }
  header .view-toggle button {
    border: 1px solid var(--border); background: #fff; padding: .25em .7em;
    cursor: pointer; font: inherit;
  }
  header .view-toggle button.active { background: var(--accent); color: #fff; }
  main { display: grid; grid-template-columns: 360px 1fr; height: calc(100vh - 42px); }
  #tree { overflow-y: auto; border-right: 1px solid var(--border); padding: .5em; background: #fff; }
  #detail { overflow-y: auto; padding: 1em 1.4em; }
  #graph-pane { display: none; grid-column: 1 / -1; height: 100%; }
  #graph-pane iframe { width: 100%; height: 100%; border: 0; display: block; }

  ul.tree { list-style: none; padding-left: 0; margin: 0; }
  ul.tree ul { list-style: none; padding-left: 1.1em; margin: 0; }
  ul.tree li { padding: 1px 0; }
  ul.tree .row {
    display: flex; align-items: center; gap: .35em; cursor: pointer;
    padding: 1px 4px; border-radius: 3px;
  }
  ul.tree .row:hover { background: var(--row-hover); }
  ul.tree .row.sel { background: var(--row-sel); }
  ul.tree .caret { width: 1em; color: var(--muted); user-select: none; }
  ul.tree .name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  ul.tree .badge {
    font-size: 11px; padding: 0 .35em; border-radius: 8px;
    background: #eee; color: var(--muted); white-space: nowrap;
  }
  ul.tree .badge.flag { background: var(--hi-red); color: #fff; }
  ul.tree .badge.flag-med { background: var(--hi-orange); color: #fff; }
  ul.tree .badge.flag-low { background: var(--hi-yellow); color: #444; }
  ul.tree .badge.done { background: var(--hi-green); color: #fff; }

  ul.tree li.kc .row .name { font-style: italic; }
  ul.tree li.reading > .row { font-weight: 600; padding-top: .3em; }
  ul.tree li.los > .row { font-weight: 500; }

  .det-h { font-size: 18px; margin: .2em 0 .1em; }
  .det-sub { color: var(--muted); margin-bottom: .8em; }
  .det-section { margin-top: 1em; padding-top: .6em; border-top: 1px solid var(--border); }
  .det-section h3 { font-size: 12px; text-transform: uppercase; letter-spacing: .04em;
                    color: var(--muted); margin: 0 0 .4em; }
  .pre-block { background: #f3f1ec; border-radius: 4px; padding: .5em .7em; margin: .25em 0;
               font-family: ui-monospace, monospace; font-size: 12.5px; white-space: pre-wrap; }
  .panel-grid { display: grid; grid-template-columns: 1fr 1fr; gap: .8em; }
  .panelist { background: #fff; border: 1px solid var(--border); border-radius: 4px; padding: .6em .8em; }
  .panelist .verdict { font-weight: 600; }
  .verdict.agree { color: var(--hi-green); }
  .verdict.disagree { color: var(--hi-red); }
  .verdict.abstain { color: var(--hi-orange); }
  .panelist .rationale { margin-top: .4em; }
  .panelist .fix { margin-top: .4em; font-style: italic; color: #444; }

  .decision-form { background: #fff; border: 1px solid var(--border); border-radius: 4px;
                    padding: .8em 1em; margin-top: 1em; }
  .decision-form label { display: block; padding: .15em 0; cursor: pointer; }
  .decision-form textarea { width: 100%; min-height: 56px; padding: .4em; font: inherit;
                            border: 1px solid var(--border); border-radius: 3px; resize: vertical; }
  .decision-form .row-actions { display: flex; gap: .5em; margin-top: .6em; }
  .decision-form button { padding: .35em .85em; font: inherit; cursor: pointer;
                          border: 1px solid var(--border); background: #fff; border-radius: 3px; }
  .decision-form button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
  .decision-form button.danger { color: var(--hi-red); }
  .decision-form .saved { color: var(--hi-green); font-size: 12px; margin-left: .5em; display: none; }
  .decision-form .current {
    margin-top: .4em; font-size: 12px; color: var(--muted);
  }
  .crosslink {
    display: inline-block; margin: 1px 4px 1px 0; padding: 1px 6px;
    background: #eef0e7; border-radius: 3px; cursor: pointer; font-size: 12px;
  }
  .crosslink:hover { background: var(--row-sel); }
  .crosslink.flagged { background: #fbe6e3; color: var(--hi-red); }
  .item-block {
    margin: .5em 0 .8em; padding: .5em .75em;
    background: #fff; border: 1px solid var(--border); border-radius: 4px;
  }
  .item-stem { font-size: 13px; }
  .item-choices {
    margin: .3em 0 .4em 1.2em; padding: 0; font-size: 12px; color: #444;
  }
  .item-choices li { padding: 1px 0; list-style: none; }
  .item-choices li.correct { color: var(--hi-green); font-weight: 500; }
  .step-row {
    margin-left: 1em; font-size: 12px; padding: 1px 0;
  }
  .step-row .step-desc { color: #444; }

  .empty { color: var(--muted); font-style: italic; }
</style>
</head>
<body>
<header>
  <h1>CFA L1 FI — Panel Review</h1>
  <span class="stat">Flags: <b id="stat-total">·</b> · Done <b id="stat-done">·</b> · Todo <b id="stat-todo">·</b></span>
  <span class="stat">Source: <b id="stat-source">{{ flag_source }}</b></span>
  <span style="flex:1"></span>
  <div class="view-toggle">
    <button id="btn-tree" class="active" onclick="setView('tree')">Tree</button>
    <button id="btn-graph" onclick="setView('graph')">Graph</button>
  </div>
</header>
<main>
  <aside id="tree">Loading tree…</aside>
  <section id="detail"><div class="empty">Click a flagged KC in the tree to begin.</div></section>
  <section id="graph-pane"><iframe id="graph-frame" src="about:blank" title="Knowledge graph"></iframe></section>
</main>
<script>
const $ = (id) => document.getElementById(id);
let TREE = null;
let SELECTED = null;

async function loadProgress() {
  const r = await fetch('/api/progress'); const p = await r.json();
  $('stat-total').textContent = p.total_flags;
  $('stat-done').textContent = p.decided;
  $('stat-todo').textContent = p.todo;
  $('stat-source').textContent = p.source;
}

async function loadTree() {
  const r = await fetch('/api/tree'); TREE = await r.json();
  renderTree();
}

function badge(text, cls) { return `<span class="badge ${cls||''}">${text}</span>`; }

function renderTree() {
  const root = TREE;
  const html = ['<ul class="tree">'];
  html.push(`<li class="topic"><div class="row"><span class="caret">▼</span><span class="name">${root.title} (${root.n_kcs} KCs)</span>${root.n_flagged_kcs ? badge('🔴' + root.n_flagged_kcs, 'flag') : ''}</div>`);
  html.push('<ul>');
  for (const r of root.children) {
    html.push(`<li class="reading" data-id="${r.id}">`);
    html.push(`<div class="row" onclick="toggle(this)"><span class="caret">▶</span><span class="name">${r.id} ${r.title} (${r.n_kcs})</span>${r.n_flagged_kcs ? badge('🔴' + r.n_flagged_kcs, 'flag') : ''}</div>`);
    html.push('<ul style="display:none">');
    for (const l of r.children) {
      const lflag = l.n_flagged_kcs;
      html.push(`<li class="los" data-id="${l.id}">`);
      html.push(`<div class="row" onclick="toggle(this)"><span class="caret">▶</span><span class="name">${l.id} — ${escapeHtml(l.title)}</span>${lflag ? badge('🔴' + lflag, 'flag') : ''}${l.n_decided_kcs ? badge('✓' + l.n_decided_kcs, 'done') : ''}</div>`);
      html.push('<ul style="display:none">');
      for (const k of l.children) {
        const flagBadge = k.flag_priority === 'high' ? badge('🔴', 'flag')
                        : k.flag_priority === 'medium' ? badge('🟠', 'flag-med')
                        : k.flag_priority === 'low' ? badge('🟡', 'flag-low') : '';
        const decBadge = k.decision ? badge('✓ ' + k.decision.replace('_',' '), 'done') : '';
        html.push(`<li class="kc" data-id="${k.id}"><div class="row" onclick="selectKc('${k.id}', this)"><span class="caret">·</span><span class="name">${escapeHtml(k.name)} <span style="color:#999;font-size:11px">(${k.kc_type}${k.step_count?', '+k.step_count+' steps':''})</span></span>${flagBadge}${decBadge}</div></li>`);
      }
      html.push('</ul></li>');
    }
    html.push('</ul></li>');
  }
  html.push('</ul></li></ul>');
  $('tree').innerHTML = html.join('');
}

function toggle(rowEl) {
  const ul = rowEl.parentElement.querySelector('ul');
  if (!ul) return;
  const open = ul.style.display !== 'none';
  ul.style.display = open ? 'none' : '';
  rowEl.querySelector('.caret').textContent = open ? '▶' : '▼';
}

function escapeHtml(s) { return String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

async function selectKc(kcId, rowEl) {
  document.querySelectorAll('.row.sel').forEach(e => e.classList.remove('sel'));
  rowEl.classList.add('sel');
  SELECTED = { type: 'kc', id: kcId };
  const r = await fetch('/api/kc/' + encodeURIComponent(kcId));
  const data = await r.json();
  renderKcDetail(data);
}

function renderKcDetail(d) {
  const kc = d.kc;
  const flag = d.flag;
  const decision = d.decision;
  const h = [];
  h.push(`<div class="det-h">${escapeHtml(kc.id)} · ${escapeHtml(kc.name)}</div>`);
  h.push(`<div class="det-sub">LOS ${kc.los_anchor} · ${escapeHtml(kc.kc_type)} · exercised by ${d.exercising_steps.length} step(s)</div>`);
  h.push(`<div class="pre-block"><b>if:</b> ${escapeHtml(kc.if_condition)}\n<b>then:</b> ${escapeHtml(kc.then_action)}</div>`);

  if (flag) {
    h.push('<div class="det-section"><h3>Panel verdicts</h3><div class="panel-grid">');
    for (const m of ['openai','gemini']) {
      const v = flag[m];
      if (!v) { h.push(`<div class="panelist empty">${m}: missing/error</div>`); continue; }
      h.push(`<div class="panelist"><span class="verdict ${v.verdict}">${v.verdict.toUpperCase()}</span> <span style="color:#666">(${v.confidence}) · ${escapeHtml(v.primary_issue||'')}</span>`);
      h.push(`<div class="rationale">${escapeHtml(v.rationale||'')}</div>`);
      if (v.suggested_fix) h.push(`<div class="fix"><b>fix:</b> ${escapeHtml(v.suggested_fix)}</div>`);
      h.push(`</div>`);
    }
    h.push('</div></div>');
  } else {
    h.push('<div class="det-section"><h3>Panel verdicts</h3><div class="empty">Not flagged — both panelists agreed with Opus.</div></div>');
  }

  h.push('<div class="det-section"><h3>Cross-links</h3>');
  h.push('<div><b>Exercising steps:</b>');
  if (d.exercising_steps.length === 0) h.push(' <span class="empty">none</span>');
  else {
    const byItem = new Map();
    d.exercising_steps.forEach(s => {
      if (!byItem.has(s.item_id)) byItem.set(s.item_id, {stem: s.item_stem, correct: s.item_correct, choices: s.item_choices, steps: []});
      byItem.get(s.item_id).steps.push(s);
    });
    for (const [itemId, info] of byItem) {
      h.push('<div class="item-block">');
      h.push(`<div class="item-stem"><b>${escapeHtml(itemId)}.</b> ${escapeHtml(info.stem || '(stem not on disk)')}</div>`);
      if (info.choices && info.choices.length) {
        h.push('<ul class="item-choices">');
        info.choices.forEach(c => {
          const isCorrect = info.correct && c.trim().startsWith(info.correct + '.');
          h.push(`<li${isCorrect?' class="correct"':''}>${escapeHtml(c)}${isCorrect?' ✓':''}</li>`);
        });
        h.push('</ul>');
      }
      info.steps.forEach(s => {
        const cls = s.flag_priority ? 'crosslink flagged' : 'crosslink';
        h.push(`<div class="step-row"><span class="${cls}">#${s.step_num}</span> <span class="step-desc">${escapeHtml(s.description)}</span></div>`);
      });
      h.push('</div>');
    }
  }
  h.push('</div>');
  h.push('<div style="margin-top:.4em"><b>Prereq incoming:</b> ');
  if (d.prereq_incoming.length === 0) h.push('<span class="empty">none</span>');
  else d.prereq_incoming.forEach(e => h.push(`<span class="${e.flag_priority?'crosslink flagged':'crosslink'}" title="${escapeHtml(e.cue_phrase)}">← ${escapeHtml(e.prereq_kc_id)}</span>`));
  h.push('</div>');
  h.push('<div style="margin-top:.4em"><b>Prereq outgoing:</b> ');
  if (d.prereq_outgoing.length === 0) h.push('<span class="empty">none</span>');
  else d.prereq_outgoing.forEach(e => h.push(`<span class="${e.flag_priority?'crosslink flagged':'crosslink'}" title="${escapeHtml(e.cue_phrase)}">→ ${escapeHtml(e.dependent_kc_id)}</span>`));
  h.push('</div></div>');

  if (flag) {
    h.push(renderDecisionForm(flag.artifact_type, flag.artifact_id, decision));
  }

  $('detail').innerHTML = h.join('');
}

function renderDecisionForm(at, aid, current) {
  const cur = current ? current.outcome : '';
  const notes = current ? current.notes : '';
  const opts = [
    ['accept_fix',    'Accept fix (apply suggested_fix)'],
    ['reject',        'Reject flag (Opus was right)'],
    ['route_hongfei', 'Route → Hongfei'],
    ['defer',         'Defer'],
  ];
  let h = `<div class="det-section"><h3>Decision</h3><div class="decision-form">`;
  for (const [val, label] of opts) {
    h += `<label><input type="radio" name="outcome" value="${val}" ${val===cur?'checked':''}> ${label}</label>`;
  }
  h += `<textarea id="dec-notes" placeholder="Notes (optional)">${escapeHtml(notes)}</textarea>`;
  h += `<div class="row-actions"><button class="primary" onclick="saveDecision('${at}','${aid}')">Save</button>`;
  if (current) h += `<button class="danger" onclick="clearDecision('${at}','${aid}')">Clear decision</button>`;
  h += `<span class="saved" id="dec-saved">saved ✓</span></div>`;
  if (current) h += `<div class="current">Current: <b>${escapeHtml(current.outcome)}</b> by ${escapeHtml(current.reviewer||'?')} · ${escapeHtml(current.timestamp)}</div>`;
  h += `</div></div>`;
  return h;
}

async function saveDecision(at, aid) {
  const sel = document.querySelector('input[name="outcome"]:checked');
  if (!sel) { alert('Pick an outcome'); return; }
  const notes = $('dec-notes').value;
  const r = await fetch('/api/decision', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({artifact_type: at, artifact_id: aid, outcome: sel.value, notes: notes})
  });
  if (r.ok) {
    $('dec-saved').style.display = 'inline';
    setTimeout(() => $('dec-saved').style.display = 'none', 1500);
    await loadProgress();
    await loadTree();
    if (SELECTED && SELECTED.type === 'kc') {
      const r2 = await fetch('/api/kc/' + encodeURIComponent(SELECTED.id));
      renderKcDetail(await r2.json());
    }
  }
}

async function clearDecision(at, aid) {
  await fetch(`/api/decision/${encodeURIComponent(at)}/${encodeURIComponent(aid)}`, {method:'DELETE'});
  await loadProgress(); await loadTree();
  if (SELECTED && SELECTED.type === 'kc') {
    const r2 = await fetch('/api/kc/' + encodeURIComponent(SELECTED.id));
    renderKcDetail(await r2.json());
  }
}

function setView(v) {
  $('btn-tree').classList.toggle('active', v==='tree');
  $('btn-graph').classList.toggle('active', v==='graph');
  $('tree').style.display = v==='tree' ? '' : 'none';
  $('detail').style.display = v==='tree' ? '' : 'none';
  $('graph-pane').style.display = v==='graph' ? 'block' : 'none';
  if (v === 'graph') {
    const f = $('graph-frame');
    if (f && f.getAttribute('src') === 'about:blank') f.setAttribute('src', '/knowledge-graph');
  }
}

loadProgress();
loadTree();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5037"))
    print(f"Starting review server on 0.0.0.0:{port}")
    print(f"  DATA_DIR      = {DATASET}")
    print(f"  DECISIONS_DIR = {REVIEW_DIR}")
    print(f"  Auth          = {'ENABLED' if REVIEW_PASSWORD else 'DISABLED (local dev)'}")
    app.run(host="0.0.0.0", port=port, debug=False)
