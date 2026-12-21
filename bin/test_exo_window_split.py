"""exo-window balance(): whatever rank order exo picks, each Mac gets its MoE layers and rank 0 the dense ones. Fake data only."""
import importlib.machinery
import importlib.util
import itertools
import os

import pytest

_here = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("exo_window_t", os.path.join(_here, "exo-window"))
ew = importlib.util.module_from_spec(importlib.util.spec_from_loader("exo_window_t", _l))
_l.exec_module(ew)

SPLIT = (3, {"Nublar": 17, "Sorna": 17, "Ingen": 8})
NAMES = {"Nublar": "Owner's Mac Studio Nublar", "Sorna": "Owner's Mac Studio Sorna", "Ingen": "Owner\u2019s Mac Studio"}


def preview(order, n_layers=45):
    n2r, r2s, idents = {}, {}, {}
    for rank, label in enumerate(order):
        n2r["n%d" % rank], idents["n%d" % rank] = "r%d" % rank, {"friendlyName": NAMES[label]}
        r2s["r%d" % rank] = {"PipelineShardMetadata": {"deviceRank": rank, "nLayers": n_layers, "startLayer": 0, "endLayer": 0}}
    return {"i1": {"shardAssignments": {"nodeToRunner": n2r, "runnerToShard": r2s}}}, idents


@pytest.mark.parametrize("order", list(itertools.permutations(["Nublar", "Sorna", "Ingen"])))
def test_balance_every_rank_order(order):
    prev, idents = preview(order)
    _, got = ew.balance(prev, idents, SPLIT)
    assert got[order[0]][0] == 0 and max(e for _, e in got.values()) == 45
    for i, label in enumerate(order):
        s, e = got[label]
        assert e - s == SPLIT[1][label] + (3 if i == 0 else 0)
    shards = [next(iter(v.values())) for v in prev["i1"]["shardAssignments"]["runnerToShard"].values()]
    assert sorted((sh["startLayer"], sh["endLayer"]) for sh in shards) == sorted(tuple(v) for v in got.values())


def test_balance_refuses_another_layer_count():
    prev, idents = preview(["Nublar", "Sorna", "Ingen"], n_layers=60)
    with pytest.raises(RuntimeError):
        ew.balance(prev, idents, SPLIT)
