"""Structured control transfers on the reduced function's nested statement lists."""

import pytest
from pycparser import CParser, c_ast
from wayward_eagle.c import stmt as cs

from deity_informant.cgen import cnodes as cn, exits
from deity_informant.cgen.statements import conditionals, goto_edges, zeroed


def _function(src):
    return (
        CParser().parse("typedef unsigned char uint8_t; typedef signed char int8_t; " + src).ext[-1]
    )


def _rewrite(body):
    fd = _function("void run(void) {" + body + "}")
    exits.simplify(fd)
    return fd.body.block_items


def test_nesting_and_destinations():
    items = _rewrite("""
        top:;
        while (playing) {
            if (ready) { goto done; }
            if (more) { goto top; }
            if (quit) { goto end; }
            update();
        }
        done:;
        finish();
        end:;
    """)
    loop, finish = items
    stop, again, quit_, _ = cs.block(loop.stmt)
    assert isinstance(cs.block(stop.iftrue)[0], c_ast.Break)
    assert isinstance(cs.block(again.iftrue)[0], c_ast.Continue)
    assert isinstance(cs.block(quit_.iftrue)[0], c_ast.Return)
    assert finish.name.name == "finish"


def test_fallthrough_keeps_condition_effect():
    effect, done = _rewrite("if (read()) {goto done;} done:; tick();")
    assert effect.expr.name.name == "read" and done.name.name == "tick"


def test_switch_break_is_not_loop_break():
    items = _rewrite("""
        while (playing) {
            switch(x) {
                case 1: { goto done; }
                default: { goto more; }
            }
            update();
            more:;
        }
        done:; tick();
    """)
    assert cs.gotos(items) == {"done": 1}
    assert any(isinstance(st, c_ast.Continue) for st in cs.walk(items))


def test_sweep_skips_only_the_other_arm():
    items = _rewrite("""
        if (up) {
            raise_pitch();
            if (low) { goto end; }
            turn();
            goto shared;
        }
        int v = read();
        drop_pitch(v);
        if (high) { goto end; }
        turn();
        shared:;
        tick();
        end:;
        finish();
    """)
    assert cs.gotos(items) == {"end": 2}
    yes, no = cs.children(items[0])
    assert yes[-1].name.name == "turn" and no[0].name == "v"
    assert items[1].name.name == "tick"


def test_unique_exit_moves_before_break():
    loop, finish = _rewrite("""
        for (;;) {
            if (done) {goto out;}
            if (stop) {break;}
            step();
        }
        cleanup();
        out:; finish();
    """)
    first, second, _ = cs.block(loop.stmt)
    assert isinstance(cs.block(first.iftrue)[0], c_ast.Break)
    cleanup, stop = cs.block(second.iftrue)
    assert isinstance(stop, c_ast.Break) and cleanup.name.name == "cleanup"
    assert finish.name.name == "finish"


@pytest.mark.parametrize(
    "body",
    [
        "if (x) {goto end;} int a=1; end:; tick(a);",
        "while(x) {if (skip) {goto end;} break;} step(); end:; done();",
        "for(;;) {if (skip) {goto end;} if (x) {break;} break;} step(); end:; done();",
        "for(;;) {int x=1; if (x) {goto end;} break;} step(x); end:; done();",
        "while(x) {for(;;) {if (skip) {goto end;} break;} continue; end:; done();}",
    ],
)
def test_keep_other_entries_and_scopes(body):
    assert cs.gotos(_rewrite(body)) == {"end": 1}


def test_reduced_edges_keep_the_others():
    fd = _function("void run(void) {a:; if (x) {goto a;} goto b; b:; done();}")
    for i, st in enumerate(x for x in cs.walk(fd.body.block_items) if cs.is_goto(x)):
        cn.prov(st).edges = [(i, i + 1)]
    before = goto_edges(fd)
    exits.simplify(fd)
    assert before == [(0, 1), (1, 2)] and goto_edges(fd) == [(0, 1)]


@pytest.mark.parametrize(
    ("signal", "code", "extra"),
    [
        ("if(x){return 1;} return 0;", "return 2;", ""),
        ("return 1;", "return code();", "emit(update());"),
    ],
)
def test_early_exit_signals(signal, code, extra):
    pred = _function(f"uint8_t update(void) {{{signal}}}")
    value = _function(f"uint8_t code(void) {{{code}}}")
    use = _function("void play(void){if(update()){return;} if(code()){return;}" + extra + "}")
    exits.predicates([pred, value, use])
    assert pred.decl.type.type.type.names == ["_Bool"]
    assert cn.is_byte(value.decl.type.type)
    assert len(use.body.block_items) == 2 + bool(extra)


def test_unsigned_boundary_and_countdown():
    fd = _function("""
      void play(void) {
        uint8_t x=read();
        if (x!=0 && (int8_t)x>=0) { update(x); }
        for(uint8_t i=3; i<4; i=i-1) { tick(); }
        for(uint8_t j=3; j<4; j=j-1) { ++j; }
        for(uint8_t k=3; k<5; k=k-1) { tick(k); }
      }
    """)
    conditionals(fd, {})
    _, branch, loop, modified, other = fd.body.block_items
    assert branch.cond.op == ">" and cn.cast_type(branch.cond.left) == "int8_t"
    assert loop.init.decls[0].init.value == "4" and loop.cond.op == "!=" and loop.next is not None
    assert modified.next is not None and other.next is not None


def test_countdown_keeps_parallel_step_order():
    fd = _function("""
        void play(void) {
          for(uint8_t i=3; i<4; x=x-1, i=i-1) { tick(i); }
          for(uint8_t j=3; j<4; j=read(), j=j-1) { tick(j); }
          for(uint8_t k=3; k<4; k=k-1) { hold(&k); }
        }
    """)
    conditionals(fd, {})
    loop, modified, escaped = fd.body.block_items
    assert [step.lvalue.name for step in loop.next.exprs] == ["x", "i"]
    assert loop.cond.op == "<"
    assert modified.cond.op == escaped.cond.op == "<"


def test_forwarded_signals_and_constant_exit():
    binary = _function("uint8_t check(void) {if (x){return 1;} return 0;}")
    relay = _function("uint8_t step(void) {return check();}")
    done = _function("uint8_t stop(void) {tick(); return 1;}")
    resume = _function("uint8_t resume(void) {tick(); return 0;}")
    entry = _function("""
        void play(void) {
            if (step()) {return;}
            if (resume()) {return;}
            if (stop()) {return;}
        }
    """)
    exits.predicates([binary, relay, done, resume, entry])
    assert relay.decl.type.type.type.names == ["_Bool"]
    for f in (done, resume):
        assert f.decl.type.type.type.names == ["void"]
        assert f.body.block_items[-1].expr is None
    test, first, second, end = entry.body.block_items
    assert test.cond.name.name == "step" and first.name.name == "resume"
    assert second.name.name == "stop" and isinstance(end, c_ast.Return)


def test_locals_at_control_flow_joins():
    """Only reads lacking an assignment on some path need an initializer."""
    fd = _function("""
        void play(void) {
            uint8_t x, y;
            if (ready()) { x = 3; y = 5; } else { y = 7; }
            uint8_t z;
            if (x) { z = y; }
            tick(z);
        }
    """)
    zeroed(fd.body.block_items)
    x, y, _, z, *_ = fd.body.block_items
    assert x.init.value == z.init.value == "0"
    assert y.init is None
