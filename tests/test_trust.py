"""TrustPolicy: one decision for every access.dm_policy (G1.7)."""

import pytest
import yaml

from hollerback.config import load_config
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy


def store(tmp_path) -> PairingStore:
    return PairingStore(path=tmp_path / "pairing.json")


def test_open_trusts_everyone():
    t = TrustPolicy("open")
    assert t.is_trusted("aci-x", "+15550000001")
    assert t.pairing is None


def test_allowlist_trusts_only_listed():
    t = TrustPolicy("allowlist", allowed_users=["+15550000001"])
    assert t.is_trusted("aci-1", "+15550000001")
    assert not t.is_trusted("aci-2", "+15550000002")
    assert not t.is_trusted("aci-1", None)  # hidden number can't match an allowlist
    assert t.pairing is None


def test_allowlist_empty_trusts_nobody():
    t = TrustPolicy("allowlist", allowed_users=[])
    assert not t.is_trusted("aci-1", "+15550000001")


def test_allowlist_ignores_pairing_approvals(tmp_path):
    # an approved pairing must not widen an allowlist
    s = store(tmp_path)
    s.approve(s.request_code("aci-2", "+15550000002"))
    t = TrustPolicy("allowlist", allowed_users=["+15550000001"], pairing=s)
    assert not t.is_trusted("aci-2", "+15550000002")


def test_pairing_delegates_to_store(tmp_path):
    s = store(tmp_path)
    t = TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    assert t.is_trusted("aci-1", "+15550000001")
    assert not t.is_trusted("aci-2", "+15550000002")
    s.approve(s.request_code("aci-2", "+15550000002"))
    assert t.is_trusted("aci-2", "+15550000002")
    assert t.pairing is s


def test_pairing_requires_store():
    with pytest.raises(ValueError):
        TrustPolicy("pairing")


@pytest.mark.parametrize("policy", ["", "Open", "allow", None])
def test_unknown_policy_rejected(policy):
    with pytest.raises(ValueError):
        TrustPolicy(policy)


def test_config_rejects_unknown_policy(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": {"dm_policy": "allow-list"}}))
    with pytest.raises(ValueError, match="dm_policy"):
        load_config(path)


def test_config_defaults_to_pairing(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": "+15550000000"}}))
    assert load_config(path).access.dm_policy == "pairing"


# ── review follow-ups (G1.7 F1, F3) ──────────────────────────────────────────

def test_pairing_trusts_config_allowlist_without_persisting_it(tmp_path):
    s = store(tmp_path)
    t = TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    assert t.is_trusted("aci-1", "+15550000001")
    s.request_code("aci-2", "+15550000002")  # writes pairing.json
    import json
    assert json.loads((tmp_path / "pairing.json").read_text())["approved"] == []


def test_removing_from_allowlist_removes_trust(tmp_path):
    s = store(tmp_path)
    TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    s.request_code("aci-2", "+15550000002")
    later = TrustPolicy("pairing", allowed_users=[], pairing=store(tmp_path))
    assert not later.is_trusted("aci-1", "+15550000001")


def _load_access(tmp_path, access):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": access}))
    return load_config(path)


def test_allowed_users_null_is_empty(tmp_path):
    assert _load_access(tmp_path, {"allowed_users": None}).access.allowed_users == []


@pytest.mark.parametrize("value", ["+15551234567", 15551234567, {"a": 1}])
def test_allowed_users_must_be_a_list(tmp_path, value):
    with pytest.raises(ValueError, match="allowed_users") as e:
        _load_access(tmp_path, {"allowed_users": value})
    assert "1555" not in str(e.value).replace("+15551234567", "", 1)  # the example, never the value


def test_allowed_users_unquoted_number_explained(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("access:\n  allowed_users:\n    - +15551234567\n")
    with pytest.raises(ValueError, match="entry 1 is not a string; quote phone numbers"):
        load_config(path)


def test_allowed_users_errors_name_the_place_not_the_number(tmp_path):
    # the error ends in the journal (review of G10.1)
    for bad, says in ((12025550123, "is not a string"), ("1-202-555-0123", "is not an E.164 number")):
        with pytest.raises(ValueError) as e:
            _load_access(tmp_path, {"allowed_users": ["+12025550100", bad]})
        assert str(e.value).startswith(f"access.allowed_users entry 2 {says}")
        assert "+15551234567" in str(e.value)  # how to write it
        assert "0123" not in str(e.value) and "0100" not in str(e.value)


def test_owner_error_does_not_repeat_a_phone_number(tmp_path):
    with pytest.raises(ValueError, match="access.owner must be a Signal account ID") as e:
        _load_access(tmp_path, {"owner": "+12025550123"})
    assert "0123" not in str(e.value) and "pairing list" in str(e.value)


def test_allowed_users_entries_stripped(tmp_path):
    cfg = _load_access(tmp_path, {"allowed_users": [" +15551234567 "]})
    assert cfg.access.allowed_users == ["+15551234567"]


# ── F5 follow-up: drop approvals duplicated in the config allowlist ──────────

def test_old_seeded_approvals_dropped_when_still_in_config(tmp_path):
    import json
    path = tmp_path / "pairing.json"
    path.write_text(json.dumps({"approved": ["+15550000001", "+15550000002"], "pending": []}))
    t = TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=PairingStore(path))
    assert t.is_trusted("aci-1", "+15550000001")  # still trusted, via config
    assert json.loads(path.read_text())["approved"] == ["+15550000002"]  # real pairing kept
    later = TrustPolicy("pairing", allowed_users=[], pairing=PairingStore(path))
    assert not later.is_trusted("aci-1", "+15550000001")  # removed from config -> no access


def test_no_write_when_nothing_duplicated(tmp_path):
    import json
    path = tmp_path / "pairing.json"
    path.write_text(json.dumps({"approved": ["+15550000002"], "pending": []}))
    before = path.stat().st_mtime_ns, path.stat().st_ino
    TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=PairingStore(path))
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == before


def test_allowlist_policy_does_not_touch_pairing_file(tmp_path):
    import json
    path = tmp_path / "pairing.json"
    path.write_text(json.dumps({"approved": ["+15550000001"], "pending": []}))
    TrustPolicy("allowlist", allowed_users=["+15550000001"], pairing=PairingStore(path))
    assert json.loads(path.read_text())["approved"] == ["+15550000001"]


@pytest.mark.parametrize("entry", ["15551234567", "+1 555 123 4567", "+1-555-123-4567", "+0123456789", "+１５５５１２３４５６７"])
def test_allowed_users_must_be_e164(tmp_path, entry):
    with pytest.raises(ValueError, match="E.164"):
        _load_access(tmp_path, {"allowed_users": [entry]})


@pytest.mark.parametrize("entry", ["+6837012", "+2908999", "+15551234567", "+447911123456"])
def test_allowed_users_accepts_valid_e164(tmp_path, entry):
    assert _load_access(tmp_path, {"allowed_users": [entry]}).access.allowed_users == [entry]


def test_legacy_goosed_config_keys_load_with_one_warning(tmp_path, caplog):
    import logging
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "daemon": {"account": "+15550000000"},
        "acp": {"enabled": True, "url": None, "manage_goosed": False},
        "signal": {"style_prompt": "be brief", "provider": "mistral", "model": "mistral-medium"},
    }))
    with caplog.at_level(logging.WARNING, logger="hollerback.config"):
        cfg = load_config(path)
    assert cfg.signal.style_prompt == "be brief"
    warnings = [r for r in caplog.records if "goosed" in r.getMessage()]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "acp" in msg and "signal.provider" in msg and "signal.model" in msg


def test_legacy_goosed_keys_not_written_back(tmp_path):
    from hollerback.config import save_config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"acp": {"enabled": True}, "signal": {"provider": "x"}}))
    save_config(load_config(path), path)
    raw = yaml.safe_load(path.read_text())
    assert "acp" not in raw and "provider" not in raw.get("signal", {})


@pytest.mark.parametrize("section", ["daemon", "access", "pairing", "sessions", "logging", "stream", "mcp", "signal"])
def test_empty_config_section_loads_with_defaults(tmp_path, section):
    # e.g. after deleting the deprecated keys, `signal:` is left with no value
    path = tmp_path / "config.yaml"
    path.write_text(f"{section}:\n")
    load_config(path)


def test_old_stream_and_sessions_sections_still_load(tmp_path):
    from hollerback.config import save_config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"sessions": {"storage": "/x"}, "stream": {"edit_interval_ms": 900}}))
    save_config(load_config(path), path)
    raw = yaml.safe_load(path.read_text())
    assert "sessions" not in raw and "stream" not in raw
