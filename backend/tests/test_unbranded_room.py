"""The Stack's two read doors into a flown flight: /view (read-only) and /ask (one question to one made-up person)."""
import hashlib
import hmac
import json
import sqlite3
import time

import pytest

from app import create_app
from app.config import Config
from app.services import lab_heartbeat
from app.services.simulation_runner import SimulationRunner

KEY = "test-push-key"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_PUSH_KEY", KEY)
    monkeypatch.setattr(lab_heartbeat, "start_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(Config, "OASIS_SIMULATION_DATA_DIR", str(tmp_path))
    sim = tmp_path / "sim_abc123"
    sim.mkdir()
    db = sqlite3.connect(sim / "twitter_simulation.db")
    db.executescript("""
      CREATE TABLE user (user_id INTEGER, name TEXT);
      CREATE TABLE post (post_id INTEGER, user_id INTEGER, content TEXT, created_at TEXT, num_likes INTEGER);
      CREATE TABLE comment (comment_id INTEGER, post_id INTEGER, user_id INTEGER, content TEXT, created_at TEXT, num_likes INTEGER);
      INSERT INTO user VALUES (0,'Ana'),(1,'Ben');
      INSERT INTO post VALUES (1,0,'Night skiing, finally','2026-12-01',3);
      INSERT INTO comment VALUES (1,1,1,'Only if the lift is cheap','2026-12-01',1);
    """)
    db.commit(); db.close()
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def signed(c, path, body, key=KEY):
    raw = json.dumps(body).encode()
    sig = hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    return c.post(path, data=raw, headers={"X-Stack-Signature": sig, "content-type": "application/json"})


def test_view_feed_reads_posts_and_replies(client):
    r = signed(client, "/api/unbranded/view", {"simulation_id": "sim_abc123", "part": "feed", "ts": int(time.time())})
    j = r.get_json()
    assert r.status_code == 200 and j["success"]
    p = j["data"]["twitter"][0]
    assert p["author"] == "Ana" and p["replies"][0]["author"] == "Ben"


def test_view_refuses_bad_signature_and_stale(client):
    assert signed(client, "/api/unbranded/view", {"simulation_id": "sim_abc123", "ts": int(time.time())}, key="wrong").status_code == 403
    assert signed(client, "/api/unbranded/view", {"simulation_id": "sim_abc123", "ts": int(time.time()) - 5000}).status_code == 400
    assert signed(client, "/api/unbranded/view", {"simulation_id": "../etc", "ts": int(time.time())}).status_code == 400


def test_ask_when_crowd_has_gone_home(client, monkeypatch):
    monkeypatch.setattr(SimulationRunner, "check_env_alive", classmethod(lambda cls, s: False))
    r = signed(client, "/api/unbranded/ask", {"simulation_id": "sim_abc123", "agent_id": 0, "question": "Why?", "ts": int(time.time())})
    assert r.status_code == 409 and r.get_json()["closed"] is True


def test_ask_returns_the_answer(client, monkeypatch):
    monkeypatch.setattr(SimulationRunner, "check_env_alive", classmethod(lambda cls, s: True))
    seen = {}

    def fake(cls, simulation_id, agent_id, prompt, platform=None, timeout=60):
        seen.update(sim=simulation_id, agent=agent_id, platform=platform, prompt=prompt)
        return {"success": True, "result": {"agent_id": agent_id, "response": "Cheaper lifts would get me there.", "platform": platform}}
    monkeypatch.setattr(SimulationRunner, "interview_agent", classmethod(fake))
    r = signed(client, "/api/unbranded/ask", {"simulation_id": "sim_abc123", "agent_id": "0", "question": "What would bring you back?", "ts": int(time.time())})
    j = r.get_json()
    assert r.status_code == 200 and j["data"]["answer"] == "Cheaper lifts would get me there."
    assert seen["agent"] == 0 and seen["platform"] == "reddit" and seen["prompt"].endswith("What would bring you back?")


def test_ask_rejects_bad_input(client):
    ts = int(time.time())
    assert signed(client, "/api/unbranded/ask", {"simulation_id": "sim_abc123", "agent_id": "x", "question": "q", "ts": ts}).status_code == 400
    assert signed(client, "/api/unbranded/ask", {"simulation_id": "sim_abc123", "agent_id": 0, "question": "", "ts": ts}).status_code == 400
