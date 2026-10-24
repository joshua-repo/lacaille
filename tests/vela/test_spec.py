"""Strategy files: what is accepted, what is refused, and that a file is the same run."""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tests.vela import synthetic
from tests.vela.test_golden import GOLDEN, engine
from vela.run.artifacts import write_run
from vela.run.spec import SpecError, load, parse
from vela.strategy.structure import Single, Vertical

EXAMPLE = Path(__file__).parents[2] / "config" / "example.toml"

VERTICAL: dict[str, Any] = {
    "label": "v",
    "data": {"symbol": "syn", "start": "2025-01-02", "end": "2025-09-30", "max_dte": 45},
    "structure": {"type": "vertical", "right": "P", "moneyness": 0.95, "width": 5},
    "entry": {"dte": {"min": 30, "max": 45}, "max_concurrent": 3, "spacing": 7},
    "exit": [
        {"type": "take_profit", "at": 0.5, "of": "max_profit"},
        {"type": "stop_loss", "at": 0.5, "of": "max_loss"},
        {"type": "time", "dte": 7},
    ],
}


def edited(**changes):
    raw = copy.deepcopy(VERTICAL)
    for path, value in changes.items():
        *parents, key = path.split("__")
        node: Any = raw
        for p in parents:
            node = node.setdefault(p, {})
        if value is None:
            node.pop(key, None)
        else:
            node[key] = value
    return raw


def test_the_committed_example_parses():
    spec = load(EXAMPLE)
    assert isinstance(spec.structure, Single) and spec.structure.side == 1
    assert spec.config.symbol == "XYZ" and not spec.gated


def test_a_vertical_file_reads_into_its_parts():
    spec = parse(VERTICAL)
    assert spec.structure == Vertical("P", 0.95, 5.0)
    assert spec.config.symbol == "SYN" and spec.pacing == (3, 7)
    assert spec.config.haircut == 0.5  # RunConfig's default, the one home of defaults
    assert spec.strategy().name == "Vertical(P 0.95x w5)"


def test_a_file_is_the_same_run_as_the_parts_it_names(tmp_path):
    # The golden put-credit run, written as a file: byte for byte the same trades.
    market = synthetic.market()
    strategy = parse(VERTICAL).strategy()
    result = engine().run(market, strategy)
    out = write_run(result, tmp_path, market=market, engine=engine(), strategy=strategy)
    assert (out / "trades.csv").read_bytes() == (GOLDEN / "put-credit" / "trades.csv").read_bytes()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (edited(structure__moneynes=0.9), "unknown keys: moneynes"),
        (edited(strategy={"type": "x"}), "unknown sections: strategy"),
        (edited(structure__moneyness=[0.9, 0.95]), "structure.moneyness is a list"),
        (edited(structure__width=None), "structure.width is required"),
        (edited(structure__type="condor"), "structure.type is one of single, vertical"),
        (edited(entry__dte=None), "entry.dte is required"),
        (edited(data__start="last monday"), "data.start is not a date"),
        (edited(data__max_dte="45"), "data.max_dte must be int"),
        (edited(gate={"type": "iv_rank"}), "gate.minimum is required"),
        (edited(exit=[{"type": "take_profit", "at": 0.5}]), "exit\\[0\\].of is required"),
        (
            edited(exit=[{"type": "take_profit", "at": 0.5, "of": "risk"}]),
            "exit\\[0\\].of is one of",
        ),
    ],
)
def test_a_file_that_cannot_be_run_as_written_is_refused(raw, message):
    with pytest.raises(SpecError, match=message):
        parse(raw)


def test_a_target_that_could_never_fire_is_refused_from_a_file():
    raw = edited(
        structure={"type": "single", "right": "C", "side": "long", "moneyness": 1.0},
        exit=[{"type": "take_profit", "at": 1.0, "of": "max_profit"}],
    )
    with pytest.raises(SpecError, match="could never fire"):
        parse(raw)


def test_a_gate_and_an_as_of_override():
    spec = parse(edited(gate={"type": "iv_rank", "minimum": 0.5}))
    assert spec.gated and spec.strategy().gate.name == "IVRank(>=0.5)"
    pinned = spec.with_data(as_of=None)
    assert pinned.structure is spec.structure


def test_a_file_run_refuses_an_uncached_symbol_like_the_flags(tmp_path, capsys):
    from vela.run.cli import main

    raw = edited(data__symbol="NOSUCHTICKER")
    file = tmp_path / "s.toml"
    file.write_text(_toml(raw))
    assert main([str(file), "--out", str(tmp_path / "runs")]) == 3
    assert "NOSUCHTICKER" in capsys.readouterr().err


def test_a_bad_file_is_a_usage_error(tmp_path, capsys):
    from vela.run.cli import main

    file = tmp_path / "s.toml"
    file.write_text("[data]\nsymbol = 'X'\n")
    assert main([str(file)]) == 2
    assert "vela:" in capsys.readouterr().err
    assert main([str(tmp_path / "missing.toml")]) == 2


def _toml(raw: dict[str, Any]) -> str:
    """Just enough TOML for these tables (tomllib reads, nothing writes)."""
    lines = []
    for key in ("label",):
        lines.append(f'{key} = "{raw[key]}"')
    for section in ("data", "structure", "entry"):
        lines.append(f"[{section}]")
        for k, v in raw[section].items():
            if isinstance(v, dict):
                inner = ", ".join(f"{a} = {b}" for a, b in v.items())
                lines.append(f"{k} = {{ {inner} }}")
            else:
                lines.append(f"{k} = {v!r}".replace("'", '"'))
    for rule in raw["exit"]:
        lines.append("[[exit]]")
        lines += [f"{k} = {v!r}".replace("'", '"') for k, v in rule.items()]
    text = "\n".join(lines) + "\n"
    assert tomllib.loads(text)  # it must round-trip
    return text
