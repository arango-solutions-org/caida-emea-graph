#!/usr/bin/env python3
"""Build the Europe / Middle East (RIPE NCC region) AS graph from CAIDA AS relationships.

Inputs (download these yourself, the sites need a browser / AUA acceptance):
  1. CAIDA serial-2 AS relationships   YYYYMM01.as-rel2.txt.bz2
     https://publicdata.caida.org/datasets/as-relationships/serial-2/
  2. RIPE NCC delegated stats (extended) delegated-ripencc-extended-latest
     https://ftp.ripe.net/pub/stats/ripencc/delegated-ripencc-extended-latest
  3. (optional) PeeringDB networks JSON  https://www.peeringdb.com/api/net
     -> adds name, network type (NSP / Content / Cable/DSL/ISP / ...) and scope.
  4. (optional) CAIDA AS-to-organisation  YYYYMM01.as-org2info.jsonl.gz
     https://publicdata.caida.org/datasets/as-organizations/
     -> adds an org name and country for ASes that are not in PeeringDB.

What it does:
  - keeps only ASNs delegated by the RIPE NCC (Europe, Middle East, parts of Central Asia)
  - keeps only relationships where BOTH ends are in that set (induced subgraph)
  - prints a profile of the result (counts, degree distribution, components, PageRank preview)
  - with --load, writes it to ArangoDB:
        asns      (document)  _key = ASN; country, delegation date, name, PeeringDB type
        transit   (edge)      customer -> provider (the customer buys transit from the provider)
        peering   (edge)      peer <-> peer, stored in BOTH directions
        graph     as_graph          asns + transit + peering
        graph     as_transit_graph  asns + transit only (for transit PageRank)
    Edge direction is chosen so that PageRank on the directed graph measures transit
    importance: customers point at the providers they buy from, peers point at each other.
    Keeping transit and peering in separate collections lets AQL traverse "transit only"
    (customer cones, upstream chains) without edge filters.

Usage:
  python build_emea_graph.py --rel 20261201.as-rel2.txt.bz2 \
      --ripe delegated-ripencc-extended-latest [--pdb net.json] [--as2org as-org2info.jsonl.gz]
  python build_emea_graph.py ... --load            # also load into ArangoDB (env vars below)

Env for --load: ARANGO_HOST, ARANGO_USER, ARANGO_PASSWORD, ARANGO_DB (default caida_emea)
"""
from __future__ import annotations

import argparse
import bz2
import collections
import gzip
import json
import os
import statistics
import sys
from pathlib import Path


def _open(path: str):
    if path.endswith(".bz2"):
        return bz2.open(path, "rt", encoding="utf-8", errors="replace")
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def read_ripe_asns(path: str) -> dict[int, dict]:
    """ASNs delegated by the RIPE NCC -> {cc, date}. Format: registry|cc|type|start|count|date|status|..."""
    out: dict[int, dict] = {}
    with _open(path) as f:
        for line in f:
            if line.startswith("#") or "|asn|" not in line:
                continue
            p = line.strip().split("|")
            if len(p) < 7 or p[0] != "ripencc" or p[1] in ("", "*"):
                continue  # header/summary rows
            if p[6] not in ("allocated", "assigned"):
                continue
            start, count = int(p[3]), int(p[4])
            for asn in range(start, start + count):
                out[asn] = {"cc": p[1], "delegated": p[5]}
    return out


def read_relationships(path: str) -> list[tuple[int, int, int]]:
    """CAIDA as-rel2: provider|customer|-1|src  or  peer|peer|0|src."""
    rels = []
    with _open(path) as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            a, b, r = line.split("|")[:3]
            rels.append((int(a), int(b), int(r)))
    return rels


def read_peeringdb(path: str) -> dict[int, dict]:
    """Accepts either the live API response (/api/net -> {"data": [...]}) or a CAIDA PeeringDB
    archive dump (peeringdb_2_dump_YYYY_MM_DD.json -> {"net": {"data": [...]}, "org": ..., ...})."""
    with _open(path) as f:
        data = json.load(f)
    if isinstance(data, dict) and "net" in data:
        data = data["net"]
    rows = data.get("data", data) if isinstance(data, dict) else data
    out = {}
    for n in rows:
        if n.get("asn"):
            out[int(n["asn"])] = {
                "name": n.get("name"),
                "pdb_type": n.get("info_type") or None,
                "pdb_scope": n.get("info_scope") or None,
                "pdb_traffic": n.get("info_traffic") or None,
            }
    return out


def read_as2org(path: str) -> dict[int, dict]:
    """CAIDA as-org2info.jsonl(.gz): Organization rows then ASN rows."""
    orgs, asn_org = {}, {}
    with _open(path) as f:
        for line in f:
            if not line.strip() or line.startswith("#"):
                continue
            r = json.loads(line)
            if r.get("type") == "Organization":
                orgs[r["organizationId"]] = {"org": r.get("name"), "org_cc": r.get("country")}
            elif r.get("type") == "ASN":
                asn_org[int(r["asn"])] = {"as_name": r.get("name"), "org_id": r.get("organizationId")}
    return {a: {**v, **orgs.get(v["org_id"], {})} for a, v in asn_org.items()}


def build(rel_path, ripe_path, pdb_path=None, as2org_path=None):
    region = read_ripe_asns(ripe_path)
    rels = read_relationships(rel_path)
    pdb = read_peeringdb(pdb_path) if pdb_path else {}
    as2org = read_as2org(as2org_path) if as2org_path else {}

    all_asns = {a for r in rels for a in r[:2]}
    kept = [(a, b, r) for a, b, r in rels if a in region and b in region]
    nodes = sorted({a for r in kept for a in r[:2]})

    docs = []
    for asn in nodes:
        d = {"_key": str(asn), "asn": asn, **region[asn]}
        o = as2org.get(asn, {})
        p = pdb.get(asn, {})
        d["name"] = p.get("name") or o.get("org") or o.get("as_name")
        d["as_name"] = o.get("as_name")
        d.update({k: p.get(k) for k in ("pdb_type", "pdb_scope", "pdb_traffic")})
        docs.append(d)

    edges: dict[str, list[dict]] = {"transit": [], "peering": []}
    for a, b, r in kept:
        if r == -1:  # a = provider, b = customer -> store customer -> provider
            edges["transit"].append({"_key": f"{b}-{a}", "_from": f"asns/{b}", "_to": f"asns/{a}"})
        else:        # peers: both directions so directed algorithms treat it symmetrically
            edges["peering"].append({"_key": f"{a}-{b}", "_from": f"asns/{a}", "_to": f"asns/{b}"})
            edges["peering"].append({"_key": f"{b}-{a}", "_from": f"asns/{b}", "_to": f"asns/{a}"})

    stats = {
        "global_asns": len(all_asns), "global_relationships": len(rels),
        "ripe_delegated_asns": len(region),
        "kept_relationships": len(kept),
        "kept_c2p": sum(1 for r in kept if r[2] == -1),
        "kept_p2p": sum(1 for r in kept if r[2] == 0),
    }
    return docs, edges, stats


def profile(docs, edges, stats) -> None:
    import networkx as nx

    print("\n=== Source ===")
    for k, v in stats.items():
        print(f"  {k:24} {v:>10,}")

    G = nx.DiGraph()
    G.add_nodes_from(d["_key"] for d in docs)
    for coll, rows in edges.items():
        for e in rows:
            G.add_edge(e["_from"][5:], e["_to"][5:], type=coll)
    U = G.to_undirected()
    deg = [d for _, d in U.degree()]
    comps = sorted((len(c) for c in nx.connected_components(U)), reverse=True)

    print("\n=== EMEA graph ===")
    print(f"  nodes (ASes)            {G.number_of_nodes():>10,}")
    print(f"  transit edges           {len(edges['transit']):>10,}  (customer -> provider)")
    print(f"  peering edges           {len(edges['peering']):>10,}  (stored both ways)")
    print(f"  distinct AS adjacencies {U.number_of_edges():>10,}")
    print(f"  components              {len(comps):>10,}  largest {comps[0]:,} ({comps[0]/len(G):.1%})")
    print(f"  degree mean / median    {statistics.mean(deg):>10.1f} / {statistics.median(deg)}")
    print(f"  degree max              {max(deg):>10,}")
    print(f"  stubs (degree 1)        {sum(1 for d in deg if d == 1):>10,}")
    types = collections.Counter(d.get("pdb_type") or "unknown" for d in docs)
    print("  PeeringDB type mix      " + ", ".join(f"{k}: {v:,}" for k, v in types.most_common()))
    ccs = collections.Counter(d["cc"] for d in docs)
    print("  top countries           " + ", ".join(f"{k}: {v:,}" for k, v in ccs.most_common(10)))

    name = {d["_key"]: d.get("name") or "" for d in docs}
    pr = nx.pagerank(G, alpha=0.85)
    print("\n=== PageRank preview (directed: customers -> providers, peers both ways) ===")
    for i, (k, v) in enumerate(sorted(pr.items(), key=lambda x: -x[1])[:25], 1):
        print(f"  {i:>2}. AS{k:<8} {v:.5f}  deg {U.degree(k):>5}  {name[k][:50]}")


def load(docs, edges) -> None:
    from arango import ArangoClient

    db_name = os.environ.get("ARANGO_DB", "caida_emea")
    client = ArangoClient(hosts=os.environ["ARANGO_HOST"])
    sys_db = client.db("_system", username=os.environ["ARANGO_USER"], password=os.environ["ARANGO_PASSWORD"])
    if not sys_db.has_database(db_name):
        sys_db.create_database(db_name)
    db = client.db(db_name, username=os.environ["ARANGO_USER"], password=os.environ["ARANGO_PASSWORD"])

    # Drops and recreates ONLY this demo's graph and collections, so re-running is idempotent.
    for g in ("as_graph", "as_transit_graph"):
        if db.has_graph(g):
            db.delete_graph(g)
    for c in ("asns", "transit", "peering"):
        if db.has_collection(c):
            db.delete_collection(c)
    db.create_collection("asns")
    db.create_collection("transit", edge=True)
    db.create_collection("peering", edge=True)
    db.create_graph("as_graph", edge_definitions=[
        {"edge_collection": c, "from_vertex_collections": ["asns"], "to_vertex_collections": ["asns"]}
        for c in ("transit", "peering")])
    db.create_graph("as_transit_graph", edge_definitions=[
        {"edge_collection": "transit", "from_vertex_collections": ["asns"], "to_vertex_collections": ["asns"]}])

    for coll, rows in (("asns", docs), ("transit", edges["transit"]), ("peering", edges["peering"])):
        for i in range(0, len(rows), 10_000):
            db.collection(coll).import_bulk(rows[i:i + 10_000], on_duplicate="replace")
    for f in ("cc", "pdb_type"):
        db.collection("asns").add_persistent_index(fields=[f])
    counts = {c: db.collection(c).count() for c in ("asns", "transit", "peering")}
    print(f"\nloaded into '{db_name}': " + ", ".join(f"{c}={n:,}" for c, n in counts.items()))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rel", required=True)
    ap.add_argument("--ripe", required=True)
    ap.add_argument("--pdb")
    ap.add_argument("--as2org")
    ap.add_argument("--load", action="store_true")
    ap.add_argument("--dump", help="also write asns/transit/peering .jsonl to this folder (for arangoimport)")
    a = ap.parse_args()

    docs, edges, stats = build(a.rel, a.ripe, a.pdb, a.as2org)
    profile(docs, edges, stats)
    if a.dump:
        out = Path(a.dump)
        out.mkdir(parents=True, exist_ok=True)
        for name, rows in (("asns", docs), ("transit", edges["transit"]), ("peering", edges["peering"])):
            with open(out / f"{name}.jsonl", "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
        print(f"\nwrote asns.jsonl, transit.jsonl, peering.jsonl to {out}/")
    if a.load:
        load(docs, edges)


if __name__ == "__main__":
    sys.exit(main())
