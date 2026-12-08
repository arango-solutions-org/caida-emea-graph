# Uses the newest matching file in data/. Override e.g. `make load REL=data/20261101.as-rel2.txt.bz2`
REL    ?= $(lastword $(sort $(wildcard data/*.as-rel2.txt.bz2)))
RIPE   ?= data/delegated-ripencc-extended-latest
PDB    ?= $(lastword $(sort $(wildcard data/net.json data/peeringdb_2_dump_*.json)))
AS2ORG ?= $(lastword $(sort $(wildcard data/*.as-org2info.jsonl.gz)))
ARGS    = --rel $(REL) --ripe $(RIPE) $(if $(PDB),--pdb $(PDB)) $(if $(AS2ORG),--as2org $(AS2ORG))

.PHONY: profile load baselines sanity lint
profile:   ; python scripts/build_emea_graph.py $(ARGS)
load:      ; python scripts/build_emea_graph.py $(ARGS) --load
baselines: ; python scripts/compute_baselines.py
sanity:    ; python scripts/run_query.py queries/00_sanity_counts.aql
lint:      ; ruff check scripts/
