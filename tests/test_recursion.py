"""Tests for recursive next-hop resolution.

Covers the model-level chain engine (selection-order candidate fallback,
loop/broken/depth handling, consistent state) and the HTTP/UDP surface
(/lookup and /probe with real loopback datagrams to the chain-tail neighbour).
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.drill import Drill, ManualClock, MAX_INDIRECT_HOPS  # noqa: E402
from app.main import DrillApp, create_app  # noqa: E402


# ---------------------------------------------------------------------------
# Model-level helpers
# ---------------------------------------------------------------------------


def make_drill():
    d = Drill(ManualClock())
    d.upsert_neighbour(name="primary", address="127.0.0.1", priority=100, primary=True, grace_seconds=30)
    d.upsert_neighbour(name="backup", address="127.0.0.2", priority=50, grace_seconds=10)
    d.upsert_neighbour(name="relay", address="127.0.0.3", priority=30)
    return d


def reasons(path):
    return [a["reason"] for a in path.attempts]


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------


def test_recursive_flag_defaults_false_and_is_stored():
    d = make_drill()
    route, applied, _ = d.announce("primary", prefix="10.0.0.0/16", next_hop="127.0.0.1")
    assert applied and route.recursive is False
    route2, _, _ = d.announce(
        "primary", prefix="10.1.0.0/16", next_hop="10.1.0.1", recursive=True
    )
    assert route2.recursive is True
    snap = d.snapshot()
    p = next(n for n in snap["neighbours"] if n["name"] == "primary")
    by_prefix = {r["prefix"]: r for r in p["routes"]}
    assert by_prefix["10.0.0.0/16"]["recursive"] is False
    assert by_prefix["10.1.0.0/16"]["recursive"] is True


def test_plain_route_resolves_to_single_hop_as_before():
    d = make_drill()
    d.announce("primary", prefix="10.10.0.0/16", next_hop="127.0.0.1")
    path = d.resolve("10.10.4.5")
    assert path.usable and path.reason is None
    assert path.indirect_hops == 0
    assert len(path.hops) == 1
    assert path.hops[0].kind == "business" and path.hops[0].recursive is False
    assert path.egress_neighbour == "primary"
    assert path.egress_next_hop == "127.0.0.1"
    assert path.attempts == []
    assert d.select("10.10.4.5").recursive is False


def test_indirect_chain_walks_to_ordinary_tail():
    d = make_drill()
    d.announce("primary", prefix="10.10.0.0/16", next_hop="10.1.1.1", recursive=True)
    d.announce("relay", prefix="10.1.1.0/24", next_hop="127.0.0.3")
    path = d.resolve("10.10.4.5")
    assert path.usable
    assert path.business.neighbour == "primary"
    assert path.business.prefix == "10.10.0.0/16"
    assert path.business.recursive is True
    assert [h.prefix for h in path.hops] == ["10.10.0.0/16", "10.1.1.0/24"]
    assert [h.kind for h in path.hops] == ["business", "tail"]
    assert [h.neighbour for h in path.hops] == ["primary", "relay"]
    assert path.indirect_hops == 1
    assert path.egress_neighbour == "relay"
    assert path.egress_next_hop == "127.0.0.3"
    assert path.attempts == []


def test_loop_candidate_falls_back_to_next_candidate_at_that_layer():
    d = make_drill()
    d.announce("primary", prefix="10.30.0.0/16", next_hop="10.3.3.1", recursive=True)
    # Best candidate for 10.3.3.x: a recursive route whose own next hop lands
    # back in the same prefix -> revisits itself -> loop.
    d.announce("primary", prefix="10.3.3.0/24", next_hop="10.3.3.2", recursive=True)
    # Same prefix, lower priority, ordinary -> the working tail.
    d.announce("backup", prefix="10.3.3.0/24", next_hop="127.0.0.2")
    path = d.resolve("10.30.9.9")
    assert path.usable
    assert "loop" in reasons(path)
    loop_attempt = next(a for a in path.attempts if a["reason"] == "loop")
    assert loop_attempt["candidate_neighbour"] == "primary"
    assert loop_attempt["candidate_prefix"] == "10.3.3.0/24"
    # Successful chain: business -> looping-but-accepted recursive candidate ->
    # ordinary backup tail.
    assert [h.neighbour for h in path.hops] == ["primary", "primary", "backup"]
    assert path.hops[-1].kind == "tail"
    assert path.hops[-1].recursive is False
    assert path.egress_neighbour == "backup"
    assert path.egress_next_hop == "127.0.0.2"


def test_broken_inner_chain_falls_back_to_sibling_candidate():
    d = make_drill()
    d.announce("primary", prefix="10.10.0.0/16", next_hop="10.1.0.1", recursive=True)
    # Best transport candidate is recursive but points at an unresolvable hop.
    d.announce("primary", prefix="10.1.0.0/24", next_hop="10.9.9.9", recursive=True)
    # Second candidate for the same transport prefix is an ordinary route.
    d.announce("backup", prefix="10.1.0.0/24", next_hop="127.0.0.2")
    path = d.resolve("10.10.4.5")
    assert path.usable
    assert "unresolvable" in reasons(path)
    assert [h.prefix for h in path.hops] == ["10.10.0.0/16", "10.1.0.0/24"]
    assert path.hops[1].neighbour == "backup" and path.hops[1].kind == "tail"
    assert path.egress_neighbour == "backup"


def test_broken_business_chain_falls_back_to_next_business_candidate():
    d = make_drill()
    # Best business route (higher priority) is recursive with a dead next hop.
    d.announce("primary", prefix="10.50.0.0/16", next_hop="10.9.9.9", recursive=True)
    # Same business prefix on backup is ordinary and usable.
    d.announce("backup", prefix="10.50.0.0/16", next_hop="127.0.0.2")
    path = d.resolve("10.50.1.1")
    assert path.usable
    assert path.business.neighbour == "backup"
    assert path.hops[0].neighbour == "backup"
    assert path.egress_neighbour == "backup"
    assert "unresolvable" in reasons(path)
    assert any(a["reason"] == "chain_unresolved" and a["layer"] == "business" for a in path.attempts)


def test_pure_loop_without_exit_is_unusable():
    d = make_drill()
    d.announce("primary", prefix="10.60.0.0/16", next_hop="10.6.6.1", recursive=True)
    d.announce("primary", prefix="10.6.6.0/24", next_hop="10.6.6.1", recursive=True)
    path = d.resolve("10.60.2.2")
    assert not path.usable
    assert path.reason == "no usable recursive chain"
    assert path.hops == [] and path.egress_neighbour is None
    assert "loop" in reasons(path)


def test_depth_limit_allows_eight_and_rejects_ninth_with_fallback():
    d = make_drill()
    # Business route counts as indirect hop 1; H1..H7 add seven more -> 8.
    d.announce("primary", prefix="10.100.0.0/16", next_hop="10.1.0.1", recursive=True)
    for i in range(1, 8):
        d.announce("primary", prefix=f"10.{i}.0.0/24", next_hop=f"10.{i + 1}.0.1", recursive=True)
    d.announce("backup", prefix="10.8.0.0/24", next_hop="127.0.0.2")
    ok = d.resolve("10.100.5.5")
    assert ok.usable and ok.indirect_hops == MAX_INDIRECT_HOPS == 8
    assert ok.egress_neighbour == "backup"
    assert reasons(ok) == []

    # Now add H8 at the 10.8.0.0/24 layer: it would be the 9th indirect hop.
    d.announce("primary", prefix="10.8.0.0/24", next_hop="10.9.0.1", recursive=True)
    # Re-announce backup's same prefix? No: the backup route already exists and
    # shares the prefix; selection order puts primary (priority 100) first.
    fb = d.resolve("10.100.5.5")
    assert fb.usable
    assert fb.indirect_hops == 8
    assert fb.egress_neighbour == "backup"
    assert "max_indirect_hops" in reasons(fb)
    depth_attempt = next(a for a in fb.attempts if a["reason"] == "max_indirect_hops")
    assert depth_attempt["candidate_prefix"] == "10.8.0.0/24"

    # A chain with no ordinary exit at the depth boundary is unusable.
    d2 = make_drill()
    d2.announce("primary", prefix="10.100.0.0/16", next_hop="10.1.0.1", recursive=True)
    for i in range(1, 10):
        d2.announce("primary", prefix=f"10.{i}.0.0/24", next_hop=f"10.{i + 1}.0.1", recursive=True)
    bad = d2.resolve("10.100.5.5")
    assert not bad.usable and bad.reason == "no usable recursive chain"
    assert "max_indirect_hops" in reasons(bad)


def test_resolution_uses_updated_state_after_withdraw_reannounce_and_expiry():
    d = make_drill()
    d.announce("primary", prefix="10.40.0.0/16", next_hop="10.4.4.1", recursive=True)
    d.announce("primary", prefix="10.4.4.0/24", next_hop="127.0.0.1")
    d.announce("backup", prefix="10.4.4.0/24", next_hop="127.0.0.2")

    path = d.resolve("10.40.7.7")
    assert path.egress_neighbour == "primary"

    # Withdraw the primary transport route -> immediate reroute to backup.
    applied, existed = d.withdraw("primary", prefix="10.4.4.0/24")
    assert applied and existed
    path = d.resolve("10.40.7.7")
    assert path.usable and path.egress_neighbour == "backup"

    # Re-announce it (ordinary) -> primary wins again by priority.
    d.announce("primary", prefix="10.4.4.0/24", next_hop="127.0.0.1")
    assert d.resolve("10.40.7.7").egress_neighbour == "primary"

    # Grace cleanup of a stale transport route also reroutes immediately.
    d.restart("primary", grace_seconds=30)
    assert d.resolve("10.40.7.7").egress_neighbour == "primary"
    # Refresh only the recursive business route; the transport stays stale.
    d.announce("primary", prefix="10.40.0.0/16", next_hop="10.4.4.1", recursive=True)
    expired = d.advance_clock(31)
    assert expired[0][0] == "primary"
    assert "10.4.4.0/24" in expired[0][1]
    assert "10.40.0.0/16" not in expired[0][1]
    path = d.resolve("10.40.7.7")
    assert path.usable
    assert path.business.stale is False
    assert path.egress_neighbour == "backup"


def test_invalid_destination_raises_bad_request():
    d = make_drill()
    with pytest.raises(Exception):
        d.resolve("not-an-ip")


# ---------------------------------------------------------------------------
# HTTP / UDP tests (real loopback datagrams)
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    state = DrillApp()
    app = create_app(state)
    with TestClient(app) as c:
        yield c


def setup_three(client):
    r = client.post(
        "/setup",
        json={
            "primary": {"name": "primary", "address": "127.0.0.1", "priority": 100, "primary": True, "grace_seconds": 30},
            "secondary": {"name": "backup", "address": "127.0.0.2", "priority": 50, "grace_seconds": 10},
        },
    )
    assert r.status_code == 200, r.text
    r = client.post("/neighbours", json={"name": "relay", "address": "127.0.0.3", "priority": 30})
    assert r.status_code == 200, r.text


def test_http_lookup_chain_and_probe_delivers_to_tail_endpoint(client):
    setup_three(client)
    r = client.post(
        "/neighbours/primary/announce",
        json={"prefix": "10.10.0.0/16", "next_hop": "10.1.1.1", "recursive": True},
    )
    assert r.status_code == 200 and r.json()["recursive"] is True
    r = client.post(
        "/neighbours/relay/announce",
        json={"prefix": "10.1.1.0/24", "next_hop": "127.0.0.3"},
    )
    assert r.status_code == 200 and r.json()["recursive"] is False

    lk = client.get("/lookup", params={"destination": "10.10.4.5"}).json()
    assert lk["matched"]["prefix"] == "10.10.0.0/16"
    assert lk["matched"]["recursive"] is True
    res = lk["resolution"]
    assert res["usable"] is True
    assert res["indirect_hops"] == 1
    assert [h["neighbour"] for h in res["hops"]] == ["primary", "relay"]
    assert res["egress_neighbour"] == "relay"
    assert res["egress_next_hop"] == "127.0.0.3"

    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True, p
    # Business prefix advertiser stays the top selected neighbour.
    assert p["selected_neighbour"] == "primary"
    assert p["next_hop"] == "10.1.1.1"
    assert p["recursive"] is True
    # The datagram is really sent to the chain-tail neighbour's endpoint.
    assert p["egress_neighbour"] == "relay"
    assert p["received_neighbour"] == "relay"
    assert p["received"] is True
    assert p["udp_mode"] == "next-hop (local address)"
    assert p["udp"]["next_hop_matches_receiver"] is True
    assert "127.0.0.3" in p["udp_target"]
    receipts = client.get("/receipts").json()["receipts"]
    last = receipts[-1]
    assert last["received_by"] == "relay"
    assert last["chain_hops"] == 2
    assert [h["neighbour"] for h in last["chain"]] == ["primary", "relay"]


def test_http_probe_loop_fallback_actually_reaches_backup(client):
    setup_three(client)
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.30.0.0/16", "next_hop": "10.3.3.1", "recursive": True})
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.3.3.0/24", "next_hop": "10.3.3.2", "recursive": True})
    client.post("/neighbours/backup/announce",
                json={"prefix": "10.3.3.0/24", "next_hop": "127.0.0.2"})

    lk = client.get("/lookup", params={"destination": "10.30.9.9"}).json()
    assert lk["resolution"]["usable"] is True
    assert lk["resolution"]["egress_neighbour"] == "backup"
    assert any(f["reason"] == "loop" for f in lk["resolution"]["fallbacks"])

    p = client.post("/probe", json={"destination": "10.30.9.9"}).json()
    assert p["sent"] is True, p
    assert p["egress_neighbour"] == "backup"
    assert p["received_neighbour"] == "backup"
    assert p["udp"]["next_hop_matches_receiver"] is True
    receipt = client.get("/receipts").json()["receipts"][-1]
    assert receipt["received_by"] == "backup"
    assert any(h["prefix"] == "10.3.3.0/24" for h in receipt["chain"])


def test_http_probe_without_usable_chain_is_not_sent(client):
    setup_three(client)
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.60.0.0/16", "next_hop": "10.6.6.1", "recursive": True})
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.6.6.0/24", "next_hop": "10.6.6.1", "recursive": True})
    p = client.post("/probe", json={"destination": "10.60.2.2"}).json()
    assert p["sent"] is False
    assert p["reason"] == "no usable recursive chain"
    assert p["received_neighbour"] is None
    assert p["udp"] is None
    assert p["resolution"]["usable"] is False
    assert any(f["reason"] == "loop" for f in p["resolution"]["fallbacks"])
    # No UDP receipt was created for this probe.
    assert client.get("/receipts").json()["receipts"] == []


def test_http_grace_expiry_reroutes_recursive_chain(client):
    setup_three(client)
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.40.0.0/16", "next_hop": "10.4.4.1", "recursive": True})
    client.post("/neighbours/primary/announce",
                json={"prefix": "10.4.4.0/24", "next_hop": "127.0.0.1"})
    client.post("/neighbours/backup/announce",
                json={"prefix": "10.4.4.0/24", "next_hop": "127.0.0.2"})

    p = client.post("/probe", json={"destination": "10.40.7.7"}).json()
    assert p["sent"] and p["egress_neighbour"] == "primary" and p["received_neighbour"] == "primary"

    r = client.post("/neighbours/primary/restart", params={"grace_seconds": 30})
    assert r.status_code == 200, r.text
    p = client.post("/probe", json={"destination": "10.40.7.7"}).json()
    assert p["sent"] and p["used_stale_route"] is True
    assert p["egress_neighbour"] == "primary" and p["received_neighbour"] == "primary"

    # Re-announce the business route on the new session (refreshes it); the
    # primary transport route remains stale and will be cleaned at expiry.
    r = client.post("/neighbours/primary/announce",
                   json={"prefix": "10.40.0.0/16", "next_hop": "10.4.4.1", "recursive": True})
    assert r.json()["action"] == "refreshed stale route"

    adv = client.post("/clock/advance", json={"seconds": 31}).json()
    assert adv["expired"][0]["neighbour"] == "primary"
    assert adv["expired"][0]["withdrawn"] == ["10.4.4.0/24"]

    lk = client.get("/lookup", params={"destination": "10.40.7.7"}).json()
    assert lk["resolution"]["egress_neighbour"] == "backup"
    assert lk["matched"]["stale"] is False

    p = client.post("/probe", json={"destination": "10.40.7.7"}).json()
    assert p["sent"] is True, p
    assert p["selected_neighbour"] == "primary"  # business prefix still primary
    assert p["used_stale_route"] is False
    assert p["egress_neighbour"] == "backup"
    assert p["received_neighbour"] == "backup"
    assert p["udp"]["next_hop_matches_receiver"] is True


def test_http_normal_route_still_forwards_directly(client):
    setup_three(client)
    client.post("/neighbours/backup/announce",
                json={"prefix": "10.70.0.0/16", "next_hop": "127.0.0.2"})
    p = client.post("/probe", json={"destination": "10.70.1.1"}).json()
    assert p["sent"] is True
    assert p["recursive"] is False
    assert p["chain_hops"] == 1 and p["indirect_hops"] == 0
    assert p["egress_neighbour"] == "backup"
    assert p["received_neighbour"] == "backup"
