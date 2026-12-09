import json
import uuid

import pytest

import notifications as n


def test_round_trip_and_render():
    msg = n.build("sla_breached", "INC-000042", ["Bob@example.com", "bob@example.com", ""],
                  {"title": "VPN", "target": "resolution", "priority": "P2", "due": "07/12/2026 17:00"})
    assert msg["to"] == ["bob@example.com"]                    # lower case, no duplicate, no empty
    again = n.parse(n.dumps(msg))
    subject, body = n.render(again, "https://desk.example.com/")
    assert subject == "[INC-000042] SLA breached: VPN"
    assert "resolution target" in body and "https://desk.example.com/tickets/INC-000042" in body


@pytest.mark.parametrize("kind", sorted(n.KINDS))
def test_every_kind_renders(kind):
    subject, body = n.render(n.build(kind, "INC-000001", ["a@example.com"], {"title": "t"}))
    assert subject.startswith("[INC-000001]") and body


@pytest.mark.parametrize("body", [
    "not json",
    "[]",
    json.dumps({"v": 2, "id": str(uuid.uuid4()), "kind": "ticket_created", "ticket": "INC-1", "to": [], "data": {}}),
    json.dumps({"v": 1, "id": "12", "kind": "ticket_created", "ticket": "INC-1", "to": [], "data": {}}),
    json.dumps({"v": 1, "id": str(uuid.uuid4()), "kind": "unknown", "ticket": "INC-1", "to": [], "data": {}}),
    json.dumps({"v": 1, "id": str(uuid.uuid4()), "kind": "ticket_created", "ticket": "X", "to": [], "data": {}}),
    json.dumps({"v": 1, "id": str(uuid.uuid4()), "kind": "ticket_created", "ticket": "INC-1", "to": ["nobody"],
                "data": {}}),
])
def test_invalid_messages_are_rejected(body):
    with pytest.raises(n.InvalidMessage):
        n.parse(body)
