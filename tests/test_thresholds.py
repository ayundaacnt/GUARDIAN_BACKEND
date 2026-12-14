"""Tests untuk ambang pilihan orang tua (tingkat ketat / sedang / longgar)."""

import pytest

from app import create_app, limiter
from app.config import Config
from app.services import alert_store, push
from tests.fake_firestore import FakeDb

CHILD, PARENT, PARENT2 = "child1", "parent1", "parent2"


class _FakeAuth:
    def verify_id_token(self, token):
        return {"uid": token}


class _FakeClassifier:
    def __init__(self, prob):
        self.prob = prob

    def predict(self, text):
        return {"label": "bully", "prob_bully": self.prob}


def _pairing(db, parent, status="active"):
    db.put(
        "pairings",
        f"{CHILD}_{parent}",
        {"uid_anak": CHILD, "uid_orangtua": parent, "status": status},
    )


# --------------- Config & helper murni ---------------


def test_levels_are_ordered_and_ketat_matches_floor():
    cfg = Config()
    lv = cfg.THRESHOLD_LEVELS
    assert lv["ketat"] < lv["sedang"] < lv["longgar"] < 1.0
    # "Ketat" = perilaku lama; tidak boleh lebih longgar dari lantai global.
    assert lv["ketat"] == cfg.BULLY_THRESHOLD
    assert cfg.DEFAULT_THRESHOLD_LEVEL in lv


@pytest.mark.parametrize("level", [None, "", "asal", 3, ["ketat"]])
def test_threshold_for_unknown_level_falls_back_to_default(level):
    cfg = Config()
    assert alert_store.threshold_for_level(level, cfg) == cfg.THRESHOLD_LEVELS["sedang"]


def test_threshold_for_known_levels():
    cfg = Config()
    for name, value in cfg.THRESHOLD_LEVELS.items():
        assert alert_store.threshold_for_level(name, cfg) == value


# --------------- Baca ambang dari Firestore ---------------


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr("app.firebase_admin_client.get_firestore", lambda: fake)
    monkeypatch.setattr("app.auth.get_firestore", lambda: fake)
    monkeypatch.setattr("app.auth.get_auth", lambda: _FakeAuth())
    fake.put("users", CHILD, {"role": "child"})
    fake.put("users", PARENT, {"role": "parent"})  # belum memilih -> default
    fake.put("users", PARENT2, {"role": "parent", "tingkat_ambang": "longgar"})
    return fake


def test_parent_thresholds_read_each_parent(db):
    _pairing(db, PARENT)
    _pairing(db, PARENT2)
    cfg = Config()
    got = alert_store.parent_thresholds_for_child(CHILD, cfg)
    assert got == {
        PARENT: cfg.THRESHOLD_LEVELS["sedang"],
        PARENT2: cfg.THRESHOLD_LEVELS["longgar"],
    }


def test_parent_thresholds_empty_without_pairing(db):
    assert alert_store.parent_thresholds_for_child(CHILD, Config()) == {}


# --------------- Endpoint /classify ---------------


@pytest.fixture
def client(db, monkeypatch):
    stored, pushed = [], []

    monkeypatch.setattr(
        "app.services.alert_store.alert_exists", lambda key: False
    )
    monkeypatch.setattr(
        "app.services.alert_store.next_alert_sequence_for_sender",
        lambda uid_anak, pengirim: 1,
    )
    monkeypatch.setattr(
        "app.services.alert_store.write_alert",
        lambda dedup_key, data: stored.append(data) or True,
    )
    monkeypatch.setattr(
        "app.services.push.send_alert_push_to_parents",
        lambda child_uid, alert_data, thresholds=None: pushed.append(thresholds) or 0,
    )
    # Gemini di thread terpisah tidak relevan di sini.
    monkeypatch.setattr(
        "app.routes.classify._fetch_explanation_async", lambda *a, **k: None
    )

    app = create_app(Config())
    app.config["TESTING"] = True
    limiter.reset()
    c = app.test_client()
    c.stored, c.pushed = stored, pushed
    return c


def _classify(client, monkeypatch, prob):
    monkeypatch.setattr(
        "app.services.classifier.get_classifier", lambda cfg: _FakeClassifier(prob)
    )
    return client.post(
        "/api/v1/classify",
        json={
            "dedup_key": f"k{prob}",
            "app_package": "com.whatsapp",
            "app_name": "WhatsApp",
            "sender": "X",
            "text": "halo",
            "posted_at": "2026-12-01T10:00:00Z",
        },
        headers={"Authorization": f"Bearer {CHILD}"},
    )


def test_below_every_parent_threshold_is_dropped(client, db, monkeypatch):
    _pairing(db, PARENT)  # sedang = 0.80
    res = _classify(client, monkeypatch, 0.75)
    assert res.get_json()["action"] == "ok"
    assert res.get_json()["reason"] == "below_parent_threshold"
    assert client.stored == [] and client.pushed == []


def test_default_level_alerts_at_or_above_sedang(client, db, monkeypatch):
    _pairing(db, PARENT)
    res = _classify(client, monkeypatch, 0.85)
    assert res.get_json()["action"] == "alerted"
    assert len(client.stored) == 1


def test_ketat_parent_gets_mid_score_alert(client, db, monkeypatch):
    db.put("users", PARENT, {"role": "parent", "tingkat_ambang": "ketat"})
    _pairing(db, PARENT)
    res = _classify(client, monkeypatch, 0.70)
    assert res.get_json()["action"] == "alerted"


def test_stored_when_any_parent_passes_and_push_gets_thresholds(
    client, db, monkeypatch
):
    # PARENT = sedang (0.80), PARENT2 = longgar (0.90): skor 0.85 lolos hanya PARENT.
    _pairing(db, PARENT)
    _pairing(db, PARENT2)
    res = _classify(client, monkeypatch, 0.85)
    assert res.get_json()["action"] == "alerted"
    assert len(client.stored) == 1
    cfg = Config()
    assert client.pushed == [
        {PARENT: cfg.THRESHOLD_LEVELS["sedang"], PARENT2: cfg.THRESHOLD_LEVELS["longgar"]}
    ]


def test_below_global_floor_never_reaches_parent_lookup(client, db, monkeypatch):
    _pairing(db, PARENT)
    res = _classify(client, monkeypatch, 0.30)
    assert res.get_json()["reason"] == "not_bully_or_below_threshold"


# --------------- Push per orang tua ---------------


def test_push_skips_parent_whose_threshold_is_higher(db, monkeypatch):
    monkeypatch.setattr(push, "_collect_tokens", lambda d, uid: [])
    _pairing(db, PARENT)
    _pairing(db, PARENT2)
    sent = []
    monkeypatch.setattr(
        push, "send_alert_push",
        lambda uid, data, exclude_tokens=None: sent.append(uid) or [f"tok-{uid}"],
    )
    push.send_alert_push_to_parents(
        CHILD,
        {"confidence": 0.85},
        thresholds={PARENT: 0.80, PARENT2: 0.90},
    )
    assert sent == [PARENT]


def test_push_without_thresholds_sends_to_all(db, monkeypatch):
    monkeypatch.setattr(push, "_collect_tokens", lambda d, uid: [])
    _pairing(db, PARENT)
    _pairing(db, PARENT2)
    sent = []
    monkeypatch.setattr(
        push, "send_alert_push",
        lambda uid, data, exclude_tokens=None: sent.append(uid) or [f"tok-{uid}"],
    )
    push.send_alert_push_to_parents(CHILD, {"confidence": 0.1})
    assert sorted(sent) == [PARENT, PARENT2]
