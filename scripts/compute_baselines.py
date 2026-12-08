#!/usr/bin/env python3
"""Compute reference metrics on the loaded EMEA AS graph and write them back to `asns`.

Why: these give you known-good values to compare the Graph Analytics Engine (PageRank) and
GraphML (embeddings) results against, and they let every query in queries/ run even before
you have used GAE or GraphML.

Attributes written to each `asns` document:
  degree         distinct neighbouring ASes (any relationship)
  n_providers    ASes this AS buys transit from          (outbound transit edges)
  n_customers    ASes that buy transit from this AS      (inbound transit edges)
  n_peers        settlement-free peers                   (peering, counted once)
  customer_cone  ASes reachable by following customer links downwards (incl. itself);
                 CAIDA's standard measure of how much of the network an AS carries
  pagerank_nx    PageRank on the directed graph as stored (damping 0.85), computed with networkx.
                 Peering is ~85% of all relationships, so this mostly rewards well-peered networks.
  pagerank_transit_nx  PageRank on transit edges only (customer -> provider): transit importance
  log_n_providers, log_n_customers, log_n_peers
                 log(1 + count): the counts are heavy-tailed (1 to 4,000+), so use these, not the raw
                 counts, as GraphML node features
  emb_fastrp     64-dim FastRP structural embedding (deterministic, seed 42), L2-normalised

Usage:
  python scripts/compute_baselines.py              # env: ARANGO_HOST/USER/PASSWORD/DB
  python scripts/compute_baselines.py --no-embed   # skip embeddings

Also creates the named graph `as_transit_graph` (asns + transit only) if it does not exist, so the
Graph Analytics Engine can run PageRank on transit alone. Nothing is dropped.
"""
from __future__ import annotations

import argparse
import collections
import os

import networkx as nx
import numpy as np
import scipy.sparse as sp

EMB_DIM = 64
SEED = 42


def connect():
    from arango import ArangoClient

    client = ArangoClient(hosts=os.environ["ARANGO_HOST"])
    return client.db(
        os.environ.get("ARANGO_DB", "caida_emea"),
        username=os.environ["ARANGO_USER"],
        password=os.environ["ARANGO_PASSWORD"],
    )


def read_graph(db) -> tuple[list[str], list[tuple[str, str, str]]]:
    keys = list(db.aql.execute("FOR a IN asns RETURN a._key", stream=True, batch_size=50_000))
    edges: list[tuple[str, str, str]] = []
    for coll, label in (("transit", "c2p"), ("peering", "p2p")):
        rows = db.aql.execute(
            f"FOR e IN {coll} RETURN [PARSE_IDENTIFIER(e._from).key, PARSE_IDENTIFIER(e._to).key]",
            stream=True,
            batch_size=50_000,
        )
        edges.extend((a, b, label) for a, b in rows)
    return keys, edges


def structural_metrics(keys: list[str], edges: list[tuple[str, str, str]]) -> dict[str, dict]:
    G = nx.DiGraph()
    G.add_nodes_from(keys)
    G.add_edges_from((a, b) for a, b, _ in edges)
    U = G.to_undirected()

    providers = collections.Counter(a for a, _, t in edges if t == "c2p")
    customers = collections.Counter(b for _, b, t in edges if t == "c2p")
    peers = collections.Counter(a for a, _, t in edges if t == "p2p")  # stored both ways -> count once per node

    # Customer cone: follow provider -> customer links (reverse of stored c2p edges).
    down = nx.DiGraph()
    down.add_nodes_from(keys)
    down.add_edges_from((b, a) for a, b, t in edges if t == "c2p")
    cone = {k: 1 + len(nx.descendants(down, k)) if down.out_degree(k) else 1 for k in keys}

    pr = nx.pagerank(G, alpha=0.85)
    T = nx.DiGraph()
    T.add_nodes_from(keys)
    T.add_edges_from((a, b) for a, b, t in edges if t == "c2p")
    pr_transit = nx.pagerank(T, alpha=0.85)
    return {
        k: {
            "degree": U.degree(k),
            "n_providers": providers[k],
            "n_customers": customers[k],
            "n_peers": peers[k],
            "customer_cone": cone[k],
            "pagerank_nx": pr[k],
            "pagerank_transit_nx": pr_transit[k],
            "log_n_providers": float(np.log1p(providers[k])),
            "log_n_customers": float(np.log1p(customers[k])),
            "log_n_peers": float(np.log1p(peers[k])),
        }
        for k in keys
    }


def fastrp(keys: list[str], edges: list[tuple[str, str, str]], dim: int = EMB_DIM) -> np.ndarray:
    """FastRP (Chen et al. 2019): random projection propagated over the normalised adjacency.

    Undirected, unweighted. Iteration weights (0, 1, 1, 1): self is ignored so the vector
    describes the neighbourhood, not the node's own random seed.
    """
    idx = {k: i for i, k in enumerate(keys)}
    n = len(keys)
    rows = [idx[a] for a, b, _ in edges] + [idx[b] for a, b, _ in edges]
    cols = [idx[b] for a, b, _ in edges] + [idx[a] for a, b, _ in edges]
    A = sp.csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(n, n))
    A.data[:] = 1.0  # collapse duplicate p2p/c2p entries
    deg = np.asarray(A.sum(axis=1)).ravel()
    S = sp.diags(1.0 / np.maximum(deg, 1)) @ A

    rng = np.random.default_rng(SEED)
    s = 3.0  # very sparse random projection (Achlioptas)
    R = rng.choice([-np.sqrt(s), 0.0, np.sqrt(s)], size=(n, dim), p=[1 / (2 * s), 1 - 1 / s, 1 / (2 * s)])

    emb = np.zeros((n, dim))
    cur = R
    for w in (1.0, 1.0, 1.0):
        cur = S @ cur
        normed = cur / (np.linalg.norm(cur, axis=1, keepdims=True) + 1e-12)
        emb += w * normed
    return emb / (np.linalg.norm(emb, axis=1, keepdims=True) + 1e-12)


def ensure_transit_graph(db) -> None:
    """Named graph over transit edges only, for transit PageRank in GAE. Idempotent, drops nothing."""
    if not db.has_graph("as_transit_graph"):
        db.create_graph("as_transit_graph", edge_definitions=[
            {"edge_collection": "transit", "from_vertex_collections": ["asns"], "to_vertex_collections": ["asns"]}])
        print("created graph as_transit_graph (asns + transit)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-embed", action="store_true")
    a = ap.parse_args()

    db = connect()
    ensure_transit_graph(db)
    keys, edges = read_graph(db)
    print(f"read {len(keys):,} ASes and {len(edges):,} edge documents (transit + peering)")

    metrics = structural_metrics(keys, edges)
    if not a.no_embed:
        emb = fastrp(keys, edges)
        for i, k in enumerate(keys):
            metrics[k]["emb_fastrp"] = [round(float(x), 6) for x in emb[i]]

    rows = [{"_key": k, **v} for k, v in metrics.items()]
    for i in range(0, len(rows), 5_000):
        db.collection("asns").import_bulk(rows[i : i + 5_000], on_duplicate="update")
    for f in ("customer_cone", "pagerank_nx", "pagerank_transit_nx", "degree"):
        db.collection("asns").add_persistent_index(fields=[f])

    for attr in ("pagerank_nx", "pagerank_transit_nx"):
        top = sorted(rows, key=lambda r: -r[attr])[:10]
        print(f"top 10 by {attr}:", ", ".join(f"AS{r['_key']}" for r in top))


if __name__ == "__main__":
    main()
