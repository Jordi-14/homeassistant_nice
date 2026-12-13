"""Paired-user edits preserve optional app metadata and recognized role names."""

import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest

from custom_components.nice_bidiwifi.errors import (
    NiceBidiConnectionError,
    NicePermissionError,
    NiceProtocolError,
)
from custom_components.nice_bidiwifi.protocol.nhk.access import (
    PairedUser,
    PairingsSnapshot,
    UserRole,
    parse_enrollment,
    parse_pairings,
    user_change_body,
    user_metadata_preserved,
    validate_user_change,
)
from tests.test_client import _client


@pytest.mark.parametrize("permission", ["ADMIN", "Admin", "aDmIn"])
def test_permission_case_variants_match_app(permission):
    frame = f'<Response type="PAIRINGS"><Users><User id="1" username="user" controllerID="source" perm="{permission}"/></Users></Response>'.encode()
    snapshot = parse_pairings(frame)
    assert snapshot.principal("user", "source").role is UserRole.ADMIN
    assert snapshot.principal("USER", "source") is None  # Identity remains exact.
    enrollment = parse_enrollment(
        f'<Response type="VERIFY"><Authentication perm="{permission}"/></Response>'.encode(),
        "VERIFY", "user", "source",
    )
    assert enrollment.role is UserRole.ADMIN


@pytest.mark.parametrize("permission,expected", [
    ("UsEr", UserRole.USER), ("DISABLE", UserRole.DISABLED),
    ("WAIT", UserRole.WAIT), ("future", UserRole.UNKNOWN),
    (" admin ", UserRole.UNKNOWN),
])
def test_other_role_vocabulary_is_normalized_without_guessing(permission, expected):
    frame = f'<Response type="PAIRINGS"><Users><User id="1" username="u" controllerID="s" perm="{permission}"/></Users></Response>'.encode()
    assert parse_pairings(frame).users[0].role is expected


def _target(**changes):
    user = PairedUser("2", "visitor", "phone", UserRole.USER, "Visitor", False,
                      "iOS phone", "17.1", "false")
    return replace(user, **changes)


def test_role_edit_roundtrips_existing_optional_attributes_and_escaping():
    frame = b'<Response type="PAIRINGS"><Users><User id="2" username="visitor" controllerID="phone" perm="user" CType="phone &amp; tablet" OSVer="17&quot;1" notify="false" desc="A &amp; B" pwd="secret"/></Users></Response>'
    target = parse_pairings(frame).users[0]
    result = ET.fromstring(user_change_body(target, UserRole.ADMIN))
    assert result.attrib == {
        "id": "2", "username": "visitor", "controllerID": "phone", "perm": "admin",
        "CType": "phone & tablet", "OSVer": '17"1', "notify": "false", "desc": "A & B",
    }
    assert "secret" not in repr(target)
    assert "secret" not in user_change_body(target, UserRole.ADMIN)
    assert "phone & tablet" not in repr(target)
    assert "CType" not in PairingsSnapshot((target,)).summary()


def test_missing_and_explicit_empty_metadata_are_distinct():
    missing = replace(_target(), client_type=None, os_version=None, notify=None)
    attributes = ET.fromstring(user_change_body(missing, UserRole.ADMIN)).attrib
    assert not {"CType", "OSVer", "notify"} & attributes.keys()
    empty = replace(missing, client_type="", os_version="", notify="")
    attributes = ET.fromstring(user_change_body(empty, UserRole.ADMIN)).attrib
    assert all(attributes[key] == "" for key in ("CType", "OSVer", "notify"))
    assert missing != empty


@pytest.mark.parametrize("key", ["CType", "OSVer", "notify"])
def test_optional_metadata_retention_is_bounded(key):
    frame = f'<Response type="PAIRINGS"><Users><User id="1" username="u" controllerID="s" perm="admin" {key}="{"x" * 1024}"/></Users></Response>'.encode()
    with pytest.raises(NiceProtocolError, match="metadata"):
        parse_pairings(frame)


@pytest.mark.parametrize("changed", [
    {"client_type": "other"}, {"os_version": "18"}, {"notify": "true"},
])
def test_metadata_change_invalidates_selected_target(changed):
    actor = PairedUser("1", "ha", "integration", UserRole.ADMIN)
    target = _target()
    fresh = PairingsSnapshot((actor, replace(target, **changed)))
    with pytest.raises(NicePermissionError, match="changed"):
        validate_user_change(fresh, actor.identity, target, "edit", UserRole.ADMIN)


def test_metadata_readback_distinguishes_omission_from_contradiction():
    target = _target()
    assert user_metadata_preserved(target, replace(target, role=UserRole.ADMIN))
    assert user_metadata_preserved(target, replace(target, notify="FALSE"))
    assert user_metadata_preserved(target, replace(target, client_type=None, os_version=None, notify=None))
    assert not user_metadata_preserved(target, replace(target, client_type=""))
    assert not user_metadata_preserved(target, replace(target, notify="true"))


def test_changed_metadata_readback_is_not_replayed(monkeypatch):
    client = _client()
    target = _target()
    actor = PairedUser("1", client.credentials.username, client.credentials.source, UserRole.ADMIN)
    snapshots = iter([
        PairingsSnapshot((actor, target)),
        PairingsSnapshot((actor, replace(target, role=UserRole.ADMIN, os_version=""))),
    ])
    monkeypatch.setattr(client, "_ensure_connected_locked", lambda: None)
    monkeypatch.setattr(client, "_read_pairings_locked", lambda: next(snapshots))
    sent = []

    def exchange(kind, body):
        sent.append((kind, body))
        return f'<Response type="{kind}"/>'.encode()

    monkeypatch.setattr(client, "_signed_exchange_locked", exchange)
    with pytest.raises(NiceBidiConnectionError, match="metadata"):
        client.change_user(target, "edit", UserRole.ADMIN)
    assert len(sent) == 1
    assert ET.fromstring(sent[0][1]).get("OSVer") == "17.1"
