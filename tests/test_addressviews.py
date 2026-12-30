"""Certified indexed stream and data-object identity."""

from types import SimpleNamespace

import pytest
from pycparser import CParser
from wayward_eagle.c import query

from deity_informant.cgen import addressviews, cnodes as cn, portable_storage


def _read(name="O0_0"):
    nodes = CParser().parse(f"int f(int a, int i) {{ return data_at({name}, a+i); }}").ext
    (call,) = query.calls(nodes[0].body)
    return nodes, query.arguments(call)[0]


@pytest.fixture(name="mod")
def _module():
    accesses = {(2, False): {104, 107}, (3, False): {105}, (4, False): {104, 105}}
    return SimpleNamespace(
        proof=SimpleNamespace(accesses=accesses),
        mem=SimpleNamespace(blocks=[(100, 120)], held=[(100, 120)], regions=[(100, 20)]),
        block_objs={0: ([(104, 108)], {})},
        bindings={},
        object_sites=lambda _b, _j: {2, 3},
        dobjs={104: ("notes", 0, {2, 3})},
        ext_len={},
        tables={},
        access_aliases={"alias": {"region": "R0", "absolute": True}},
        own_accesses=lambda pc, write: accesses.get((pc, write), set()),
    )


def _origin(pc=4, targets=(104, 105), slot="data", write=False):
    return cn.Origin((pc,), write, (100, 119), frozenset(targets), "read", slot)


def test_stream_extent_is_relative_to_block_and_sparse(mod):
    nodes, obj = _read()
    assert addressviews.bind(nodes, mod)[obj] == {
        "name": "O0_0",
        "kind": "object",
        "region": "B0",
        "offset": 4,
        "length": 4,
        "indices": [0, 1, 3],
    }


@pytest.mark.parametrize("addresses", [set(), {99}, {108}, {120}])
def test_every_stream_site_must_have_targets_in_the_extent(mod, addresses):
    nodes, _ = _read()
    mod.proof.accesses[3, False] = addresses
    assert not addressviews.bind(nodes, mod)


@pytest.mark.parametrize("access", [((2,), True), ((9,), False)])
def test_contradictory_access_on_stream(mod, access):
    nodes, obj = _read()
    cn.prov(obj).access = access
    assert not addressviews.bind(nodes, mod)


def test_unregistered_or_relocated_stream(mod):
    assert not addressviews.bind(_read("O0_1")[0], mod)
    mod.bindings[0, 0] = [99]
    assert not addressviews.bind(_read()[0], mod)


def test_named_view_through_absolute_alias(mod):
    nodes, obj = _read("alias")
    cn.prov(obj).origin = _origin()
    mod.proof.accesses[2, False] = {104}
    mod.proof.accesses[3, True] = {106}
    assert addressviews.bind(nodes, mod)[obj] == {
        "name": "notes",
        "kind": "object",
        "region": "R0",
        "offset": 4,
        "length": 3,
    }


@pytest.mark.parametrize(
    "origin",
    [
        None,
        _origin(8),
        _origin(slot="pointer_low"),
        _origin(write=True),
        _origin(targets=()),
        _origin(targets=(104,)),
    ],
)
def test_region_needs_complete_read_certificate(mod, origin):
    nodes, obj = _read("R0")
    cn.prov(obj).origin = origin
    assert not addressviews.bind(nodes, mod)


def test_overlap_and_distinct_backings(mod):
    nodes, obj = _read("R0")
    cn.prov(obj).origin = _origin()
    mod.dobjs[105] = "more", ("held", 0), {3}
    assert addressviews.bind(nodes, mod)[obj]["name"] == "notes"
    mod.dobjs[105] = "more", 0, {3}
    assert not addressviews.bind(nodes, mod)


def test_no_inference_from_extent_alone(mod):
    nodes, obj = _read("R0")
    cn.prov(obj).origin = _origin()
    mod.dobjs[104] = "notes", 0, {2}
    assert not addressviews.bind(nodes, mod)


def test_missing_or_partial_evidence(mod):
    nodes, obj = _read("alias")
    cn.prov(obj).origin = _origin()
    mod.ext_len[104] = 2
    assert not addressviews.bind(nodes, mod)
    mod.ext_len.clear()
    cn.prov(obj).companions = (_origin(None),)
    assert not addressviews.bind(nodes, mod)
    mod.proof = None
    assert not addressviews.bind(_read()[0], mod)


def test_stream_rejects_an_unregistered_site_at_the_same_addresses(mod):
    nodes, obj = _read()
    cn.prov(obj).origin = _origin()
    assert not addressviews.bind(nodes, mod)


def test_region_requires_matching_absolute_view(mod):
    nodes, obj = _read("alias")
    cn.prov(obj).origin = _origin()
    mod.access_aliases["alias"]["offset"] = 1
    assert not addressviews.bind(nodes, mod)


def test_alias_does_not_inherit_block_object_by_name(mod):
    nodes, obj = _read("alias")
    mod.access_aliases["alias"]["region"] = "O0_0"
    cn.prov(obj).origin = _origin()
    assert not addressviews.bind(nodes, mod)


def test_relocated_stream_is_not_substituted_by_neighbour(mod):
    nodes, obj = _read("O0_1")
    mod.block_objs[0][0].append((104, 108))
    mod.bindings[0, 0] = [108, 104]
    assert addressviews.bind(nodes, mod)[obj]["name"] == "O0_1"
    mod.bindings[0, 1] = [104, 108]
    assert not addressviews.bind(nodes, mod)


def test_out_of_region_object_cannot_back_in_range_alias(mod):
    nodes, obj = _read("alias")
    cn.prov(obj).origin = _origin()
    mod.proof.accesses[2, False].add(120)
    assert not addressviews.bind(nodes, mod)


def test_declared_parameter_shadows_registered_stream(mod):
    nodes = CParser().parse("""
        int helper(void);
        int f(int *O0_0, int i) { return data_at(O0_0, helper() + i); }
    """).ext
    assert not addressviews.bind(nodes, mod)


def _displaced(mod, write=False):
    nodes = CParser().parse("""
        int f(int v, int i) { return data_at(alias, ROOT + 18 + offsets[v] + i); }
    """).ext
    (call,) = query.calls(nodes[0].body)
    obj, address = query.arguments(call)
    cn.prov(address.left.left).word_kind = "relocated"
    cn.prov(obj).origin = cn.Origin(
        (0, 9, 8), write, (98, 120), frozenset({102, 109, 111}), "data", "data"
    )
    mod.mem.base = lambda base: ("ROOT", base - 80)
    mod.tables[8, (40, 10, 0)] = "offsets"
    mod.proof.ran = bool
    mod.proof.bases = {(8, write, 2): {(98, 4)}, (9, write, 2): {(108, 1), (108, 3)}}
    mod.access = SimpleNamespace(last_slots=lambda proof: {(8, write): 2, (9, write): 2})
    mod.proof.accesses.update({(8, write): {102}, (9, write): {109, 111}})
    return nodes, obj


@pytest.mark.parametrize("write", [False, True])
def test_displaced_rows_have_individual_certified_indices(mod, write):
    nodes, obj = _displaced(mod, write)
    storage = addressviews.bind(nodes, mod)[obj]
    assert storage == {
        "kind": "object",
        "name": "R0[ROOT+18+offsets]",
        "region": "R0",
        "offset": 2,
        "base": 98,
        "length": 10,
        "indices": [0, 7, 9],
        "rows": [{"offset": 0, "indices": [4]}, {"offset": 10, "indices": [1, 3]}],
    }


@pytest.mark.parametrize("pairs", [set(), {(99, 3)}, {(98, 11)}, {(98, 260)}, {(98, 3)}])
def test_displacement_requires_matching_copy_base_index_and_data_slot(mod, pairs):
    nodes, _ = _displaced(mod)
    mod.proof.bases[8, False, 2] = pairs
    assert not addressviews.bind(nodes, mod)


def test_displaced_conflicting_relocation_or_backing(mod):
    nodes, _ = _displaced(mod)
    mod.mem.base = lambda base: ("OTHER", base - 80)
    assert not addressviews.bind(nodes, mod)
    mod.mem.base = lambda base: ("ROOT", base - 80)
    mod.mem.regions = [(100, 10)]
    assert not addressviews.bind(nodes, mod)


def test_displaced_table_order_is_part_of_proof(mod):
    nodes, _ = _displaced(mod)
    mod.tables = {(8, (40, 0, 10)): "offsets"}
    assert not addressviews.bind(nodes, mod)


def test_displaced_requires_exact_targets_and_relocated_anchor(mod):
    nodes, obj = _displaced(mod)
    (call,) = query.calls(nodes[0].body)
    anchor = query.arguments(call)[1].left.left
    cn.prov(anchor).word_kind = ""
    assert not addressviews.bind(nodes, mod)
    cn.prov(anchor).word_kind = "relocated"
    cn.prov(obj).origin = cn.Origin(
        (0, 9, 8), False, (98, 120), frozenset({102, 109}), "data", "data"
    )
    assert not addressviews.bind(nodes, mod)
    mod.tables.clear()
    assert not addressviews.bind(nodes, mod)


def test_ssa_displacement_needs_a_consistent_base_and_span(mod):
    _, obj = _displaced(mod, True)
    evidence = cn.prov(obj).origin
    offsets = (40, 10, 0)

    def descriptor(base, end):
        return portable_storage.displaced_rows(mod, "R0", (100, end), evidence, (base, offsets))

    assert descriptor(97, 112) is None
    assert descriptor(98, 111) is None
    view = descriptor(98, 112)
    assert view["rows"] == [{"offset": 0, "indices": [4]}, {"offset": 10, "indices": [1, 3]}]
    assert (view["offset"], view["indices"]) == (2, [0, 7, 9])
