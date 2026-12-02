#!/usr/bin/env python3
"""Live rehearsal for recursive next-hop resolution against a running server.

Drives the new ``recursive`` announce flag over HTTP and checks, with real
loopback UDP delivery:

  1. indirect forwarding: a flagged business prefix resolves through a
     transport prefix advertised by a third (relay) neighbour; the probe is
     really received by the chain-tail neighbour's UDP endpoint;
  2. loop fallback: the best recursive transport candidate loops back onto
     itself; the resolver skips it at that layer and uses the next ordinary
     candidate (backup), whose endpoint receives the probe;
  3. broken-chain / no-chain behaviour: a dead next hop falls back to the
     next business candidate; a pure loop yields ``sent=false``;
  4. grace-end reroute: while the primary's stale transport route survives
     (stale) the chain egresses at primary; after clock advance cleans it,
     the same business prefix resolves via the backup transport and the
     probe is received by backup.

Usage: python3 scripts/rehearse_recursion.py [base_url]
       (default http://127.0.0.1:8000)
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def call(method, path, payload=None, params=""):
    url = BASE + path + (f"?{params}" if params else "")
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode()
            if "application/json" not in resp.headers.get("content-type", ""):
                return resp.status, raw[:80]
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def check(name, ok, detail):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    if not ok:
        FAILURES.append(name)


def probe(dest):
    code, body = call("POST", "/probe", {"destination": dest})
    if code != 200:
        raise SystemExit(f"probe {dest} failed: HTTP {code} {body}")
    return body


def lookup(dest):
    code, body = call("GET", f"/lookup?destination={dest}")
    if code != 200:
        raise SystemExit(f"lookup {dest} failed: HTTP {code} {body}")
    return body


def announce(nb, prefix, hop=None, recursive=False):
    payload = {"prefix": prefix, "recursive": recursive}
    if hop:
        payload["next_hop"] = hop
    code, body = call("POST", f"/neighbours/{nb}/announce", payload)
    ok = code == 200 and body.get("applied") is True
    check(
        f"announce {nb} {prefix} recursive={recursive}",
        ok,
        body.get("action", body) if isinstance(body, dict) else body,
    )
    return body


def fallback_reasons(doc):
    return [f.get("reason") for f in doc.get("resolution", {}).get("fallbacks", [])]


def main():
    call("POST", "/reset")

    code, _ = call("POST", "/setup", {
        "primary": {"name": "primary", "address": "127.0.0.1", "priority": 100,
                    "primary": True, "grace_seconds": 30},
        "secondary": {"name": "backup", "address": "127.0.0.2", "priority": 50,
                      "grace_seconds": 10},
    })
    check("setup primary/backup on loopback", code == 200, f"HTTP {code}")
    code, _ = call("POST", "/neighbours",
                   {"name": "relay", "address": "127.0.0.3", "priority": 30})
    check("add relay neighbour at 127.0.0.3", code == 200, f"HTTP {code}")

    # ------------------------------------------------------------------
    # 1. Indirect forwarding: recursive business route -> relay transport
    # ------------------------------------------------------------------
    announce("primary", "10.10.0.0/16", "10.1.1.1", recursive=True)
    announce("relay", "10.1.1.0/24", "127.0.0.3")  # ordinary tail route

    lk = lookup("10.10.4.5")
    res = lk["resolution"]
    check(
        "lookup indirect chain shape",
        lk["matched"]["prefix"] == "10.10.0.0/16" and lk["matched"]["recursive"] is True
        and res["usable"] and res["indirect_hops"] == 1
        and [h["neighbour"] for h in res["hops"]] == ["primary", "relay"]
        and res["egress_neighbour"] == "relay" and res["egress_next_hop"] == "127.0.0.3"
        and res["fallbacks"] == [],
        f"hops={[(h['neighbour'], h['prefix'], h['kind']) for h in res['hops']]} "
        f"egress={res['egress_neighbour']}",
    )

    p = probe("10.10.4.5")
    check(
        "probe indirect: sent to relay tail, really received by relay",
        p["sent"] and p["selected_neighbour"] == "primary" and p["recursive"] is True
        and p["egress_neighbour"] == "relay" and p["received_neighbour"] == "relay"
        and p["received"] is True and p["udp_mode"] == "next-hop (local address)"
        and p["udp"]["next_hop_matches_receiver"] is True
        and "127.0.0.3" in (p["udp_target"] or ""),
        f"selected={p['selected_neighbour']} egress={p['egress_neighbour']} "
        f"recv={p['received_neighbour']} mode={p['udp_mode']} target={p['udp_target']} "
        f"rtt={p['udp'].get('latency_ms')}ms",
    )
    code, receipts = call("GET", "/receipts", params="limit=10")
    last = receipts["receipts"][-1] if receipts.get("receipts") else {}
    check(
        "receipt evidence: relay endpoint holds the chain",
        last.get("received_by") == "relay" and last.get("chain_hops") == 2
        and [h["neighbour"] for h in last.get("chain", [])] == ["primary", "relay"],
        f"last_receipt={last.get('received_by')} chain_hops={last.get('chain_hops')}",
    )

    # ------------------------------------------------------------------
    # 2. Loop fallback: best transport candidate loops; next candidate wins
    # ------------------------------------------------------------------
    announce("primary", "10.30.0.0/16", "10.3.3.1", recursive=True)
    announce("primary", "10.3.3.0/24", "10.3.3.2", recursive=True)   # self-loop candidate
    announce("backup", "10.3.3.0/24", "127.0.0.2")                 # ordinary fallback

    lk = lookup("10.30.9.9")
    res = lk["resolution"]
    check(
        "lookup loop fallback resolves via backup",
        res["usable"] and res["egress_neighbour"] == "backup"
        and "loop" in fallback_reasons(lk)
        and [h["neighbour"] for h in res["hops"]] == ["primary", "primary", "backup"],
        f"egress={res['egress_neighbour']} fallbacks={fallback_reasons(lk)}",
    )
    p = probe("10.30.9.9")
    check(
        "probe loop fallback: datagram received by backup",
        p["sent"] and p["egress_neighbour"] == "backup"
        and p["received_neighbour"] == "backup"
        and p["udp"]["next_hop_matches_receiver"] is True,
        f"egress={p.get('egress_neighbour')} recv={p.get('received_neighbour')} "
        f"fallbacks={[f['reason'] for f in p['resolution']['fallbacks']]}",
    )

    # ------------------------------------------------------------------
    # 3a. Broken chain at the business layer -> next business candidate
    # ------------------------------------------------------------------
    announce("primary", "10.50.0.0/16", "10.9.9.9", recursive=True)  # dead next hop
    announce("backup", "10.50.0.0/16", "127.0.0.2")                # ordinary same prefix

    p = probe("10.50.1.1")
    check(
        "broken business chain falls back to backup business route",
        p["sent"] and p["selected_neighbour"] == "backup"
        and p["egress_neighbour"] == "backup" and p["received_neighbour"] == "backup"
        and "unresolvable" in [f["reason"] for f in p["resolution"]["fallbacks"]],
        f"selected={p.get('selected_neighbour')} recv={p.get('received_neighbour')} "
        f"reasons={[f['reason'] for f in p['resolution']['fallbacks']]}",
    )

    # ------------------------------------------------------------------
    # 3b. Pure loop with no ordinary exit -> no chain, probe not sent
    # ------------------------------------------------------------------
    announce("primary", "10.60.0.0/16", "10.6.6.1", recursive=True)
    announce("primary", "10.6.6.0/24", "10.6.6.1", recursive=True)  # loops forever

    before = call("GET", "/receipts", params="limit=1")[1]["receipts"]
    p = probe("10.60.2.2")
    after = call("GET", "/receipts", params="limit=1")[1]["receipts"]
    check(
        "no usable chain => probe not sent",
        p["sent"] is False and p["reason"] == "no usable recursive chain"
        and p["received_neighbour"] is None and p["udp"] is None
        and "loop" in [f["reason"] for f in p["resolution"]["fallbacks"]]
        and len(before) == len(after),
        f"sent={p['sent']} reason={p['reason']} reasons="
        f"{[f['reason'] for f in p['resolution']['fallbacks']]}",
    )

    # ------------------------------------------------------------------
    # 4. Grace-end reroute of a recursive chain
    # ------------------------------------------------------------------
    announce("primary", "10.40.0.0/16", "10.4.4.1", recursive=True)
    announce("primary", "10.4.4.0/24", "127.0.0.1")   # preferred transport (stale after restart)
    announce("backup", "10.4.4.0/24", "127.0.0.2")    # fallback transport

    p = probe("10.40.7.7")
    check(
        "grace scenario baseline: chain egresses primary",
        p["sent"] and p["egress_neighbour"] == "primary" and p["received_neighbour"] == "primary",
        f"egress={p.get('egress_neighbour')} recv={p.get('received_neighbour')}",
    )

    code, r = call("POST", "/neighbours/primary/restart", params="grace_seconds=30")
    check("primary restart with 30s grace", code == 200 and r["neighbour"]["restarting"],
          f"session=v{r['neighbour']['session']} retained={r['retained_routes']}")

    p = probe("10.40.7.7")
    check(
        "during grace: stale primary transport still resolves the chain",
        p["sent"] and p["used_stale_route"] is True
        and p["egress_neighbour"] == "primary" and p["received_neighbour"] == "primary",
        f"stale={p['used_stale_route']} egress={p.get('egress_neighbour')} recv={p.get('received_neighbour')}",
    )

    # Refresh the business route on the new session only; the primary
    # transport /24 stays unrefreshed and is cleaned at grace expiry.
    code, body = call("POST", "/neighbours/primary/announce",
                      {"prefix": "10.40.0.0/16", "next_hop": "10.4.4.1", "recursive": True})
    check("re-announce recursive business route refreshes stale",
          code == 200 and body.get("action") == "refreshed stale route", body.get("action"))

    code, adv = call("POST", "/clock/advance", {"seconds": 31})
    expired = adv["expired"][0] if adv.get("expired") else {}
    check(
        "grace expiry cleans the stale primary transport",
        code == 200 and expired.get("neighbour") == "primary"
        and "10.4.4.0/24" in expired.get("withdrawn", [])
        and "10.40.0.0/16" not in expired.get("withdrawn", []),
        f"expired={expired}",
    )

    lk = lookup("10.40.7.7")
    check(
        "after grace: lookup reroutes the chain to backup transport",
        lk["resolution"]["usable"] and lk["resolution"]["egress_neighbour"] == "backup"
        and lk["matched"]["stale"] is False
        and lk["resolution"]["hops"][-1]["neighbour"] == "backup",
        f"egress={lk['resolution']['egress_neighbour']} hops="
        f"{[(h['neighbour'], h['prefix']) for h in lk['resolution']['hops']]}",
    )
    p = probe("10.40.7.7")
    check(
        "after grace: probe delivered to backup endpoint (reroute evidence)",
        p["sent"] and p["selected_neighbour"] == "primary" and p["used_stale_route"] is False
        and p["egress_neighbour"] == "backup" and p["received_neighbour"] == "backup"
        and p["udp"]["next_hop_matches_receiver"] is True,
        f"selected={p['selected_neighbour']} egress={p.get('egress_neighbour')} "
        f"recv={p.get('received_neighbour')} target={p.get('udp_target')}",
    )

    # ------------------------------------------------------------------
    # 5. Ordinary route keeps the old direct behaviour
    # ------------------------------------------------------------------
    announce("backup", "10.70.0.0/16", "127.0.0.2")
    p = probe("10.70.1.1")
    check(
        "ordinary route forwards as before",
        p["sent"] and p["recursive"] is False and p["chain_hops"] == 1
        and p["egress_neighbour"] == "backup" and p["received_neighbour"] == "backup",
        f"hops={p['chain_hops']} egress={p.get('egress_neighbour')} recv={p.get('received_neighbour')}",
    )

    code, _ = call("GET", "/docs")
    check("/docs available", code == 200, f"HTTP {code}")

    print()
    if FAILURES:
        print(f"FAILED checks: {FAILURES}")
        sys.exit(1)
    print("All recursive-rehearsal checks passed.")


if __name__ == "__main__":
    main()
