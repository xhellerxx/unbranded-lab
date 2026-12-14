"""
unbranded fork: fly a flight plan sent from The Stack, end to end, without anyone opening the lab.

POST /api/unbranded/fly
  Body (JSON): { flight_id, title, question, plan, rounds, ts }
  Header: X-Stack-Signature = HMAC-SHA256(LAB_PUSH_KEY, exact body), hex.
  Reached without the lab password (Caddy routes /api/unbranded/* straight here);
  the signature is the only way in.

The orchestrator drives the lab's own API in-process (Flask test client), the same five
steps a person clicks through: read the plan, build the world, cast the crowd, fly, debrief.
Each step reports back to The Stack over the signed channel. The finished report goes to
The Stack through the existing debrief push, filed there as a hypothesis.
One flight at a time: the box is sized for one crowd.
"""

import hashlib
import hmac
import io
import json
import os
import threading
import time
import urllib.request

from flask import Blueprint, current_app, jsonify, request

from ..utils.logger import get_logger

logger = get_logger('mirofish')
unbranded_bp = Blueprint('unbranded', __name__)

_HB = os.environ.get("HEARTBEAT_URL", "https://unbranded-underwrite.xhellerx.workers.dev/api/lab/heartbeat")
STATUS_URL = os.environ.get("FLIGHT_STATUS_URL", _HB.rsplit("/", 1)[0] + "/flight-status")
_busy = threading.Lock()


def _key():
    return os.environ.get("LAB_PUSH_KEY", "").strip()


def _sign(raw: bytes) -> str:
    return hmac.new(_key().encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _provenance(c, lab, rounds_run):
    """What a flight was built with, so The Stack can file it with its record (model, crowd size, rounds)."""
    from ..config import Config
    prov = {"model": str(Config.LLM_MODEL_NAME or "")[:80], "memory": "Zep Cloud", "rounds_run": rounds_run,
            "engine": "MiroFish (AGPL-3.0)"}
    try:
        st = (c.get(f"/api/simulation/{lab.get('simulation_id')}").get_json(silent=True) or {}).get("data") or {}
        prov["agents"] = int(st.get("profiles_count") or st.get("entities_count") or 0)
    except Exception:  # noqa: BLE001
        pass
    return prov


def _report(flight_id, step, state, detail="", lab=None, prov=None):
    """Tell The Stack where the flight is. Never raises."""
    if not _key():
        return
    try:
        body = json.dumps({"flight_id": flight_id, "step": step, "state": state, "detail": str(detail)[:600],
                           "lab": lab or {}, "prov": prov or {}, "ts": int(time.time())}).encode("utf-8")
        req = urllib.request.Request(STATUS_URL, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Lab-Signature": _sign(body),
            "User-Agent": "unbranded-lab/1.0 (+https://unbranded.inc)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Flight status push failed ({flight_id} {step} {state}): {e}")


@unbranded_bp.route('/fly', methods=['POST'])
def fly():
    if not _key():
        return jsonify({"success": False, "error": "Flights from The Stack are not configured on this lab."}), 503
    raw = request.get_data(cache=True) or b""
    got = (request.headers.get("X-Stack-Signature") or "").lower()
    if not got or not hmac.compare_digest(_sign(raw), got):
        return jsonify({"success": False, "error": "Bad signature."}), 403
    try:
        b = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return jsonify({"success": False, "error": "Malformed request."}), 400
    if abs(time.time() - int(b.get("ts") or 0)) > 900:
        return jsonify({"success": False, "error": "Stale request."}), 400
    flight_id = int(b.get("flight_id") or 0)
    plan = str(b.get("plan") or "")
    question = str(b.get("question") or "").strip()
    if not flight_id or len(plan) < 40 or not question:
        return jsonify({"success": False, "error": "A flight needs its id, its question and its plan."}), 400
    rounds = max(5, min(40, int(b.get("rounds") or 20)))
    if not _busy.acquire(blocking=False):
        return jsonify({"success": False, "error": "The lab is already flying. One flight at a time."}), 409
    app = current_app._get_current_object()
    title = str(b.get("title") or "Flight")[:80]
    t = threading.Thread(target=_run, args=(app, flight_id, title, question, plan, rounds), daemon=True)
    t.start()
    return jsonify({"success": True, "data": {"flight_id": flight_id, "accepted": True}}), 202


def _wait(fn, ok, bad, timeout, every=10):
    """Poll fn() until ok(result) or bad(result) or timeout. Returns (result, reason)."""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if ok(last):
            return last, "ok"
        if bad(last):
            return last, "failed"
        time.sleep(every)
    return last, "timeout"


def _run(app, flight_id, title, question, plan, rounds):
    lab = {}
    try:
        with app.test_client() as c:
            # 1. Read the plan: ontology from the flight plan document.
            _report(flight_id, "reading", "running", "Reading the flight plan.", lab)
            r = c.post("/api/graph/ontology/generate", data={
                "files": (io.BytesIO(plan.encode("utf-8")), "flight_plan.md"),
                "simulation_requirement": question,
                "project_name": title,
            }, content_type="multipart/form-data")
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("Reading the plan failed: " + str(j.get("error") or r.status_code))
            lab["project_id"] = j["data"]["project_id"]

            # 2. Build the world: the memory graph the crowd will live in.
            _report(flight_id, "building", "running", "Building the world from the plan.", lab)
            r = c.post("/api/graph/build", json={"project_id": lab["project_id"]})
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("Building the world failed: " + str(j.get("error") or r.status_code))
            task_id = j["data"]["task_id"]
            res, why = _wait(lambda: (c.get(f"/api/graph/task/{task_id}").get_json(silent=True) or {}).get("data") or {},
                             lambda d: d.get("status") == "completed", lambda d: d.get("status") == "failed", 45 * 60, 15)
            if why != "ok":
                raise RuntimeError("Building the world " + ("failed: " + str(res.get("error")) if why == "failed" else "took too long."))
            proj = (c.get(f"/api/graph/project/{lab['project_id']}").get_json(silent=True) or {}).get("data") or {}
            lab["graph_id"] = proj.get("graph_id")

            # 3. Cast the crowd.
            _report(flight_id, "casting", "running", "Casting the crowd.", lab)
            r = c.post("/api/simulation/create", json={"project_id": lab["project_id"], "graph_id": lab.get("graph_id")})
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("Creating the flight failed: " + str(j.get("error") or r.status_code))
            lab["simulation_id"] = j["data"]["simulation_id"]
            _report(flight_id, "casting", "running", "Casting the crowd.", lab)
            r = c.post("/api/simulation/prepare", json={"simulation_id": lab["simulation_id"]})
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("Casting failed: " + str(j.get("error") or r.status_code))
            ptask = (j.get("data") or {}).get("task_id")
            if not (j.get("data") or {}).get("already_prepared"):
                res, why = _wait(lambda: (c.post("/api/simulation/prepare/status", json={"task_id": ptask, "simulation_id": lab["simulation_id"]}).get_json(silent=True) or {}).get("data") or {},
                                 lambda d: d.get("status") in ("completed", "ready"), lambda d: d.get("status") == "failed", 60 * 60, 15)
                if why != "ok":
                    raise RuntimeError("Casting " + ("failed: " + str(res.get("message") or res.get("error")) if why == "failed" else "took too long."))

            # 4. Fly.
            _report(flight_id, "flying", "running", f"Flying {rounds} rounds.", lab)
            r = c.post("/api/simulation/start", json={"simulation_id": lab["simulation_id"], "platform": "parallel",
                                                      "max_rounds": rounds, "enable_graph_memory_update": True})
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("Take-off failed: " + str(j.get("error") or r.status_code))
            seen = {"round": -1}

            def run_status():
                d = (c.get(f"/api/simulation/{lab['simulation_id']}/run-status").get_json(silent=True) or {}).get("data") or {}
                rd = d.get("current_round")
                if isinstance(rd, int) and rd != seen["round"]:
                    seen["round"] = rd
                    _report(flight_id, "flying", "running", f"Round {rd} of {rounds}.", lab)
                return d
            res, why = _wait(run_status, lambda d: d.get("runner_status") in ("completed", "stopped"),
                             lambda d: d.get("runner_status") == "failed", 4 * 60 * 60, 30)
            if why == "timeout":
                raise RuntimeError("The flight ran past four hours and was left running for review in the back room.")
            # A failed run that recorded actions still gets a debrief, marked partial by the report step.

            # 5. Debrief: the report goes to The Stack through the signed debrief push.
            _report(flight_id, "debriefing", "running", "Writing the debrief." + (" The flight stopped early; the debrief will say it is partial." if why == "failed" else ""), lab)
            r = c.post("/api/report/generate", json={"simulation_id": lab["simulation_id"]})
            j = r.get_json(silent=True) or {}
            if r.status_code >= 400 or not j.get("success"):
                raise RuntimeError("The debrief could not start: " + str(j.get("error") or r.status_code))
            d0 = j.get("data") or {}
            lab["report_id"] = d0.get("report_id")
            if d0.get("status") != "completed" and not d0.get("already_generated"):
                rtask = d0.get("task_id")
                res, why2 = _wait(lambda: (c.post("/api/report/generate/status", json={"task_id": rtask, "simulation_id": lab["simulation_id"]}).get_json(silent=True) or {}).get("data") or {},
                                  lambda d: d.get("status") == "completed", lambda d: d.get("status") == "failed", 60 * 60, 20)
                if why2 != "ok":
                    raise RuntimeError("The debrief " + ("failed." if why2 == "failed" else "took too long."))
                lab["report_id"] = lab.get("report_id") or (res.get("result") or {}).get("report_id")
            _report(flight_id, "landed", "done", "Landed. The debrief is filed in The Stack as synthetic responses.", lab,
                    _provenance(c, lab, max(seen["round"], 0)))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Flight {flight_id} failed: {e}")
        _report(flight_id, "failed", "failed", str(e), lab)
    finally:
        _busy.release()


# ---------------------------------------------------------------------------------------------
# POST /api/unbranded/view  (signed, read-only)
#   Body: { simulation_id, part: "summary"|"feed"|"crowd"|"timeline"|"graph", ts }
# The Stack's Flight room reads a flown flight through this one door, server to server, so nobody
# opens the lab to watch a flight. Nothing here changes anything; the signature is the only way in.
# ---------------------------------------------------------------------------------------------
_SAFE_ID = __import__("re").compile(r"^[A-Za-z0-9_\-]{4,80}$")


def _signed_body():
    if not _key():
        return None, (jsonify({"success": False, "error": "Not configured."}), 503)
    raw = request.get_data(cache=True) or b""
    got = (request.headers.get("X-Stack-Signature") or "").lower()
    if not got or not hmac.compare_digest(_sign(raw), got):
        return None, (jsonify({"success": False, "error": "Bad signature."}), 403)
    try:
        b = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, (jsonify({"success": False, "error": "Malformed request."}), 400)
    if abs(time.time() - int(b.get("ts") or 0)) > 900:
        return None, (jsonify({"success": False, "error": "Stale request."}), 400)
    return b, None


def _sqlite_rows(db_path, sql, args=()):
    import sqlite3
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _clip(s, n=600):
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[:n - 1] + "…"


def _feed(sim_dir):
    """Posts and replies from both simulated platforms, with who wrote them, newest round last."""
    out = {}
    for plat in ("twitter", "reddit"):
        db = os.path.join(sim_dir, f"{plat}_simulation.db")
        users = {r.get("user_id"): (r.get("name") or r.get("user_name") or f"Person {r.get('user_id')}")
                 for r in _sqlite_rows(db, "SELECT * FROM user")}
        posts = _sqlite_rows(db, "SELECT * FROM post ORDER BY created_at ASC LIMIT 400")
        comments = _sqlite_rows(db, "SELECT * FROM comment ORDER BY created_at ASC LIMIT 1200")
        by_post = {}
        for c in comments:
            by_post.setdefault(c.get("post_id"), []).append({
                "author": users.get(c.get("user_id"), f"Person {c.get('user_id')}"), "user_id": c.get("user_id"),
                "text": _clip(c.get("content"), 500), "likes": c.get("num_likes") or 0, "at": str(c.get("created_at") or "")})
        out[plat] = [{
            "post_id": p.get("post_id"), "author": users.get(p.get("user_id"), f"Person {p.get('user_id')}"),
            "user_id": p.get("user_id"), "text": _clip(p.get("content") or p.get("quote_content"), 900),
            "repost_of": p.get("original_post_id"), "likes": p.get("num_likes") or 0, "dislikes": p.get("num_dislikes") or 0,
            "shares": p.get("num_shares") or 0, "at": str(p.get("created_at") or ""), "replies": by_post.get(p.get("post_id"), [])[:40]
        } for p in posts]
    return out


def _crowd(c, sim):
    """Each simulated person: who the lab made them, and how much they did."""
    people = {}
    for plat in ("reddit", "twitter"):
        d = (c.get(f"/api/simulation/{sim}/profiles?platform={plat}").get_json(silent=True) or {}).get("data") or {}
        for p in d.get("profiles") or []:
            k = str(p.get("user_id", p.get("agent_id", len(people))))
            cur = people.setdefault(k, {"agent_id": k})
            cur["name"] = cur.get("name") or p.get("name") or p.get("realname") or p.get("username") or p.get("user_name")
            cur["handle"] = cur.get("handle") or p.get("username") or p.get("user_name")
            for f in ("bio", "persona", "profession", "age", "gender", "country", "mbti"):
                if p.get(f) and not cur.get(f):
                    cur[f] = _clip(p.get(f), 900 if f == "persona" else 200)
    stats = (c.get(f"/api/simulation/{sim}/agent-stats").get_json(silent=True) or {}).get("data") or {}
    for s in stats.get("stats") or stats.get("agents") or []:
        k = str(s.get("agent_id"))
        cur = people.setdefault(k, {"agent_id": k, "name": s.get("agent_name")})
        cur["actions"] = s.get("total_actions", 0)
        cur["action_types"] = s.get("action_types", {})
    return sorted(people.values(), key=lambda x: -(x.get("actions") or 0))


@unbranded_bp.route('/view', methods=['POST'])
def view():
    b, err = _signed_body()
    if err:
        return err
    sim = str(b.get("simulation_id") or "")
    part = str(b.get("part") or "summary")
    if not _SAFE_ID.match(sim):
        return jsonify({"success": False, "error": "Unknown flight."}), 400
    from ..config import Config
    sim_dir = os.path.join(Config.OASIS_SIMULATION_DATA_DIR, sim)
    if not os.path.isdir(sim_dir):
        return jsonify({"success": False, "error": "This flight is no longer on the lab."}), 404
    c = current_app.test_client()
    try:
        if part == "feed":
            data = _feed(sim_dir)
        elif part == "crowd":
            data = {"people": _crowd(c, sim)}
        elif part == "timeline":
            t = (c.get(f"/api/simulation/{sim}/timeline").get_json(silent=True) or {}).get("data") or {}
            data = {"rounds": t.get("timeline") or t.get("rounds") or []}
        elif part == "graph":
            st = (c.get(f"/api/simulation/{sim}").get_json(silent=True) or {}).get("data") or {}
            gid = st.get("graph_id") or ""
            g = (c.get(f"/api/graph/data/{gid}").get_json(silent=True) or {}).get("data") or {} if gid else {}
            nodes = (g.get("nodes") or [])[:300]
            keep = {n.get("uuid") for n in nodes}
            edges = [e for e in (g.get("edges") or []) if e.get("source_node_uuid") in keep and e.get("target_node_uuid") in keep][:900]
            data = {"nodes": [{"id": n.get("uuid"), "name": _clip(n.get("name"), 80), "kind": (n.get("labels") or ["Entity"])[-1],
                               "summary": _clip(n.get("summary"), 400)} for n in nodes],
                    "edges": [{"from": e.get("source_node_uuid"), "to": e.get("target_node_uuid"), "label": _clip(e.get("name"), 60),
                               "fact": _clip(e.get("fact"), 300)} for e in edges]}
        else:
            st = (c.get(f"/api/simulation/{sim}").get_json(silent=True) or {}).get("data") or {}
            rs = (c.get(f"/api/simulation/{sim}/run-status").get_json(silent=True) or {}).get("data") or {}
            data = {"status": st.get("status"), "profiles": st.get("profiles_count"), "rounds": rs.get("current_round"),
                    "total_rounds": rs.get("total_rounds"), "twitter_actions": rs.get("twitter_actions_count"),
                    "reddit_actions": rs.get("reddit_actions_count")}
        return jsonify({"success": True, "data": data})
    except Exception as e:  # noqa: BLE001
        logger.error(f"view {part} failed: {e}")
        return jsonify({"success": False, "error": "The lab couldn't read that part of the flight."}), 500


# ---------------------------------------------------------------------------------------------
# POST /api/unbranded/ask  (signed)
#   Body: { simulation_id, agent_id, question, ts }
# Step 5 from inside The Stack: put one question to one made-up person in a flown crowd.
# Works only while that flight's world is still open on the lab (until the next flight or a restart).
# The answer is suggested by the simulator. The Stack labels it and never treats it as a quote.
# ---------------------------------------------------------------------------------------------
@unbranded_bp.route('/ask', methods=['POST'])
def ask():
    b, err = _signed_body()
    if err:
        return err
    sim = str(b.get("simulation_id") or "")
    if not _SAFE_ID.match(sim):
        return jsonify({"success": False, "error": "Unknown flight."}), 400
    try:
        agent_id = int(b.get("agent_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Unknown person."}), 400
    question = str(b.get("question") or "").strip()
    if not question or len(question) > 4000:
        return jsonify({"success": False, "error": "Ask one question, under 4000 characters."}), 400
    from ..services.simulation_runner import SimulationRunner
    try:
        alive = SimulationRunner.check_env_alive(sim)
    except Exception:  # noqa: BLE001
        alive = False
    if not alive:
        return jsonify({"success": False, "closed": True,
                        "error": "This crowd has gone home. Its world closes when the next flight starts or the lab restarts."}), 409
    c = current_app.test_client()
    r = c.post("/api/simulation/interview", json={"simulation_id": sim, "agent_id": agent_id, "prompt": question,
                                                  "platform": "reddit", "timeout": 90})
    j = r.get_json(silent=True) or {}
    d = j.get("data") or {}
    res = d.get("result") or {}
    text = res.get("response")
    if not text and isinstance(res.get("platforms"), dict):
        text = next((v.get("response") for v in res["platforms"].values() if isinstance(v, dict) and v.get("response")), None)
    if r.status_code >= 400 or not j.get("success") or not text:
        why = j.get("error") or d.get("error") or ("The lab answered " + str(r.status_code))
        code = 504 if r.status_code == 504 else 502
        return jsonify({"success": False, "error": _clip(why, 300)}), code
    return jsonify({"success": True, "data": {"agent_id": agent_id, "answer": _clip(text, 4000)}})
