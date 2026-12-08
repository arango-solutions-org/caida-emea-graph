# EMEA Internet Graph: PageRank and node embeddings on real network data

An enablement kit for the **Arango Graph Analytics Engine (GAE)** and **GraphML**, built on a real,
publicly available network graph: the business relationships between the ~30k networks
(autonomous systems) registered in Europe and the Middle East.

It walks through the end-to-end workflow: load a real graph, run PageRank in GAE, generate embeddings
with GraphML, and query the results in AQL.

| Method | What it shows | How you check it |
|---|---|---|
| **PageRank** | Which networks are most central, and how the answer changes with the edges you rank over | Compare with the **customer cone** (CAIDA's standard ranking method) and the networkx reference values |
| **Node embeddings** | "Find networks like this one" by vector similarity | Sanity-check that similarities vary; compare with the FastRP reference embeddings |

## Contents

```
scripts/build_emea_graph.py    filter CAIDA to the RIPE region, profile it, load it
scripts/compute_baselines.py   reference metrics: degree, customer cone, PageRank (networkx), FastRP embeddings
scripts/run_query.py           run any file in queries/ with bind variables, print a table
queries/                       17 AQL queries, from sanity checks to embedding evaluation
data/                          put the downloaded source files here (git-ignored)
```

## What is an AS?

An **autonomous system (AS)** is one network on the internet that controls its own routing, identified
by a number (ASN): BT is AS2856, Deutsche Telekom AS3320, Cloudflare AS13335. Networks connect in two ways:

- **Transit (customer -> provider):** the customer pays the provider to reach the rest of the internet.
- **Peering (peer <-> peer):** two networks exchange their own traffic for free, often at an exchange such as LINX.

CAIDA infers these relationships from public BGP routing data every month.

## Data model

```
asns     (vertices)  _key = ASN
         asn, cc (country), delegated, name, as_name, pdb_type, pdb_scope, pdb_traffic
         + after compute_baselines.py: degree, n_providers, n_customers, n_peers,
           customer_cone, pagerank_nx, pagerank_transit_nx, log_n_*, emb_fastrp
transit  (edges)     customer -> provider          _key "<customer>-<provider>"
peering  (edges)     peer -> peer, both directions _key "<a>-<b>" and "<b>-<a>"
as_graph          (named graph: asns + transit + peering)
as_transit_graph  (named graph: asns + transit only, for transit PageRank)
```

**Edge direction is deliberate.** Customers point at the providers they buy from, so on the directed
graph PageRank flows *up* the transit hierarchy and measures how much of the network depends on you.
Peering is stored both ways so it adds no direction bias. Keeping transit and peering in separate
collections means "transit only" questions (customer cone, upstream chain) are plain traversals.

**Scope.** The graph keeps a network only if the RIPE NCC (the registry for Europe, the Middle East and
parts of Central Asia) delegated its ASN, and an edge only if both ends are in that set. US-registered
carriers (Lumen, Cogent) and their links therefore drop out. Present it as *the European interconnection
graph*, not *the internet*.

## 1 · Get the data

The sources require a browser download (CAIDA asks you to accept its Acceptable Use Agreement).
Put the files in `data/`:

| File | Where | Required |
|---|---|---|
| `YYYYMM01.as-rel2.txt.bz2` (latest) | https://publicdata.caida.org/datasets/as-relationships/serial-2/ | yes |
| `delegated-ripencc-extended-latest` | https://ftp.ripe.net/pub/stats/ripencc/delegated-ripencc-extended-latest | yes |
| `peeringdb_2_dump_YYYY_MM_DD.json` (latest day) | https://publicdata.caida.org/datasets/peeringdb/ (CAIDA's daily PeeringDB archive), or the live API https://www.peeringdb.com/api/net saved as `net.json` (rate-limited without an API key) | recommended: names + network type for the embedding check |
| `YYYYMM01.as-org2info.jsonl.gz` | https://publicdata.caida.org/datasets/as-organizations/ | optional: organisation names where PeeringDB has none |

## 2 · Install and configure

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # set ARANGO_HOST, ARANGO_USER, ARANGO_PASSWORD, ARANGO_DB
set -a; source .env; set +a
```

`ARANGO_DB` defaults to `caida_emea`. It is created if it does not exist. Loading drops and recreates
only this demo's collections (`asns`, `transit`, `peering`) and graph (`as_graph`).

## 3 · Profile, then load

```bash
# profile only: counts, degree distribution, components, type/country mix, top-25 PageRank preview
python scripts/build_emea_graph.py --rel data/*.as-rel2.txt.bz2 \
  --ripe data/delegated-ripencc-extended-latest --pdb data/peeringdb_2_dump_*.json

# same, and load into ArangoDB
python scripts/build_emea_graph.py --rel data/*.as-rel2.txt.bz2 \
  --ripe data/delegated-ripencc-extended-latest --pdb data/peeringdb_2_dump_*.json --load

# or write JSONL for arangoimport instead of loading directly
python scripts/build_emea_graph.py ... --dump out/
```

The `Makefile` wraps these: `make profile`, `make load`, `make baselines`.

## 4 · Compute the reference metrics

```bash
python scripts/compute_baselines.py
```

Writes `degree`, `n_providers`, `n_customers`, `n_peers` (plus `log_n_*` versions), `customer_cone`,
`pagerank_nx`, `pagerank_transit_nx` and a 64-dim `emb_fastrp` embedding onto every `asns` document (under a minute at this size). It also creates the `as_transit_graph` named graph if missing. These serve two purposes:

1. Every query below works straight away, before you touch GAE or GraphML.
2. They are the known-good answers you compare the platform's results against.

`customer_cone` is computed independently of PageRank (it counts everyone below you in the transit
hierarchy), which is what makes the PageRank comparison in query 09 meaningful.

## 5 · Run PageRank in the Graph Analytics Engine

Run PageRank **twice** with the GAE UI or API (see https://docs.arango.ai):

| Run | Graph | Measures | Import as |
|---|---|---|---|
| A | `as_graph` (transit + peering) | Overall connectedness. Peering is ~85% of relationships, so well-peered hosting and IXP-heavy networks dominate | `pagerank_gae` |
| B | `as_transit_graph` (transit only) | Transit importance: who the region's traffic ultimately depends on | `pagerank_transit_gae` |

GAE writes results to **their own collection** (e.g. `pageRank_out`), one document per vertex:

```json
{ "id": "asns/1018", "pagerank": 0.0000050928126201730635 }
```

Copy the scores onto the `asns` documents so every query can use them. This writes to `asns`; re-run it
after each GAE run, with the output collection of that run:

```bash
python scripts/run_query.py queries/15_import_gae_pagerank.aql results=pageRank_out attr=pagerank_gae
python scripts/run_query.py queries/15_import_gae_pagerank.aql results=<run B output> attr=pagerank_transit_gae
```

Then compare each against the reference values and against the customer cone:

```bash
python scripts/run_query.py queries/08_top_pagerank.aql attr=pagerank_gae
python scripts/run_query.py queries/09_pagerank_vs_cone_vs_degree.aql attr=pagerank_gae
python scripts/run_query.py queries/09_pagerank_vs_cone_vs_degree.aql attr=pagerank_transit_gae
```

GAE should match `pagerank_nx` / `pagerank_transit_nx`. On the December 2026 data, run A's top 10 was
identical to `pagerank_nx`.

**What to expect, and the teaching point.** Run A overlaps with degree (43 of the top 50) far more than
with the customer cone (15 of 50). Its top two are i3D.net and Hetzner (4,000+ and 3,000+ peers, cones
under 130). Run B should instead surface the carriers the cone ranks highest: Arelion, GTT, Orange,
Telecom Italia Sparkle, Deutsche Telekom. Same algorithm, different edges, different meaning of
"important". Always say which graph you ran it on.

## 6 · Generate node embeddings with GraphML

Generate embeddings for the `asns` vertices of `as_graph` with GraphML and store them in an attribute
such as **`emb_graphml`** (see the GraphML section of https://docs.arango.ai). GraphML generates the
embeddings **unsupervised**, from graph structure alone, so the same vectors serve both uses: similarity
search here, and features for a supervised model later.

**Node features to select:** `log_n_providers`, `log_n_customers`, `log_n_peers` (written by
`compute_baselines.py`). Use the log versions: the raw counts run from 1 to 4,000+ and, unscaled, they
swamp the model. Leave out the PeeringDB fields (`pdb_type`, `pdb_scope`, `pdb_traffic`), which are
self-reported and missing for ~75% of networks, names and identifiers, and `degree`, `pagerank_*`, `customer_cone` (already graph summaries).
`cc` (country) is optional: without it, "similar" means similar role; with it, similar role *and* place.

**Reading the results:** run query 17 on a network you know. If most matches have a `relation` (they
are its own customers or peers), the embedding groups by *neighbourhood*: who you are connected to. If
matches share a shape but no relation, it groups by *role*. FastRP on this data is strongly
neighbourhood-driven: BT's and Arelion's nearest matches are almost all their own small customers.

**Sanity check:** if query 11 returns similarity 1.0 for very different networks, the embeddings have
collapsed (all vectors pointing the same way). Regenerate them with the log-scaled features.

Then use them:

```bash
python scripts/run_query.py queries/11_similar_networks.aql asn=2856 emb=emb_graphml
python scripts/run_query.py queries/14_similar_but_not_connected.aql asn=5511 emb=emb_graphml
```

Run the same queries with `emb=emb_fastrp` to compare against the simple baseline.

### Optional: vector index

Query 12 uses `APPROX_NEAR_COSINE`, which needs a vector index on the embedding attribute:

```python
db.collection("asns").add_index({
    "name": "asns_emb_graphml", "type": "vector", "fields": ["emb_graphml"],
    "params": {"metric": "cosine", "dimension": 64, "nLists": 100},   # dimension = your embedding size
})
```

At about 30k vertices the brute-force query (11) is already fast. The index is there to show the
production pattern.

## Queries

Run any query with `python scripts/run_query.py queries/<file> key=value ...`. Defaults are declared
in each file's header, or paste the query into the web UI and supply the bind variables there.

| # | Query | Shows |
|---|---|---|
| 00 | `sanity_counts` | What was loaded; whether baselines have been computed |
| 01 | `country_mix` | ASes per country |
| 02 | `network_types` | PeeringDB type mix, the labels used to judge the embeddings |
| 03 | `biggest_transit_providers` | Most direct customers, the "obvious" answer before any algorithm |
| 04 | `neighbourhood` | One network's providers, customers and peers (`asn=`) |
| 05 | `upstream_chain` | Transit chains from a network up to the top of the regional hierarchy |
| 06 | `customer_cone` | Everyone who depends on a network for transit, by country |
| 07 | `shortest_path` | Shortest relationship path between two networks (`src=`, `dst=`) |
| 08 | `top_pagerank` | Top networks by any PageRank attribute (`attr=`) |
| 09 | `pagerank_vs_cone_vs_degree` | **The PageRank validation:** top-N overlap with customer cone and degree |
| 10 | `pagerank_leader_per_country` | Highest-PageRank network per country |
| 11 | `similar_networks` | Nearest neighbours by embedding, exact (`emb=`) |
| 12 | `similar_networks_vector_index` | Same with a vector index (approximate) |
| 14 | `similar_but_not_connected` | Similar role, no direct link: lookalikes and potential peers |
| 15 | `import_gae_pagerank` | **Writes.** Copies GAE PageRank output (`results=`) onto `asns.<attr>` |
| 16 | `explain_similarity` | Why two networks are close (`a=`, `b=`): shared providers / upstream / customers / peers, and how alike their counts are |
| 17 | `similar_with_reasons` | Query 11 plus evidence per result: shared neighbours, shape, and whether it is directly connected |

Traversal queries start with `WITH asns`. Clusters require this for traversals over named edge collections.

## Suggested enablement flow (45-60 min)

1. **The data (5 min):** what an AS is, transit vs peering, the profile output. Queries 00-02.
2. **Graph basics (10 min):** a known network's neighbourhood and upstream chain, and its customer cone.
   Queries 04-06 on BT (2856) or Deutsche Telekom (3320).
3. **The naive answer (5 min):** "who matters?" by direct customer count. Query 03.
4. **PageRank (15 min):** run it in GAE, import the scores (query 15), look at the top 25 (query 08), then **check it** (query 09).
   Discuss the networks with high PageRank but a small cone: well-peered networks that are central
   without selling much transit. That is the insight degree counting misses.
5. **Embeddings (15 min):** generate with GraphML, then use them: similar networks (11) and
   similar-but-not-connected (14). Then ask *why*: query 17 shows the evidence behind each match and
   query 16 drills into one pair. Compare with `emb=emb_fastrp`.
6. **Wrap-up:** what changes on a customer's graph (fraud rings, supply chains, telco topology): the
   same two questions, "what is central?" and "what looks like this?", plus the same discipline of
   checking results against something independent.

## Interpreting results honestly

- **Which edges you rank over matters more than direction.** With peering included, PageRank largely
  tracks how well-peered a network is. On transit only it measures transit importance. Say which you ran.
- **High PageRank does not mean big network.** It means the region's paths depend on you. Content networks
  with heavy peering can rank surprisingly high, which is worth discussing.
- **Embeddings capture structure only.** They will not know two networks are in the same country unless
  that shows up in who connects to whom. Most networks (64%) have the same 1-2 providers and nothing
  else, so for small networks "similar" mostly means "connected to the same providers".
- **CAIDA relationships are inferred,** not ground truth. CAIDA reports high accuracy, but some edges
  will be wrong.
- **Region cut.** Removing non-RIPE networks removes some providers. Networks that buy transit mainly
  from US carriers look less connected than they are.

## Licence and citation

The relationship and organisation data come from CAIDA under its Acceptable Use Agreement
(https://www.caida.org/about/legal/aua/public_aua/), which requires citation:

> The CAIDA AS Relationships Dataset, <month used>, https://www.caida.org/catalog/datasets/as-relationships/

The RIPE NCC delegation statistics and PeeringDB data are public. Check their terms before any
external or customer-facing use. This repo contains code only; no data is redistributed.
