"""A strategy written down: one TOML file, read into the parts of Decision 30.

    vela config/long-call.toml

The file says what to trade and how to leave it; the components it names are
the library's (`Single`, `Vertical`, `Expiry`, `Pacing`, the gates, the exit
rules), so a long call or a short put is a file, not code.

Three rules make a file safe to trust:

- **Nothing is guessed.** An unknown section or key is refused -- a typo must
  not silently run the default -- and the signal parameters (structure, entry
  window, exits) have no defaults, as `VerticalSpread`'s never did.
  Execution, book and pricing default from `RunConfig`, still the one home of
  defaults.
- **Pairs are tables, lists are reserved.** `dte = {min, max}` and `[[exit]]`,
  so that "a list is an axis" can hold without exceptions when combos come.
  Until then a list is refused, by name.
- **What ran is recorded.** The parsed file goes into `summary.json` as
  `config`, beside the parts in `strategy.params`.
"""

from __future__ import annotations

import copy
import datetime as dt
import itertools
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from vela.engine.loop import BacktestEngine
from vela.instrument import Right
from vela.run.config import RunConfig
from vela.strategy.built import Built
from vela.strategy.exits import OF, ExitRule, StopLoss, TakeProfit, TimeExit
from vela.strategy.gate import AlwaysOpen, Gate, IVRank
from vela.strategy.pacing import Pacing
from vela.strategy.structure import Expiry, Single, Structure, Vertical

SECTIONS = (
    "label",
    "data",
    "structure",
    "entry",
    "gate",
    "exit",
    "execution",
    "book",
    "pricing",
    "split",
)
#: Where a list may stand, making an axis: the strategy and its costs. Not the
#: data (a combo is one dataset, loaded once), not pricing (the rate decides the
#: solved IVs, so it is part of the dataset), not the split.
AXIS_SECTIONS = ("structure", "entry", "gate", "book", "execution")
#: A combo larger than this is refused: it is a sign of a grid nobody meant.
MAX_CELLS = 500


class SpecError(ValueError):
    """A strategy file that cannot be run as written."""


def _walk_for_lists(value: Any, where: str) -> None:
    if isinstance(value, list):
        raise SpecError(
            f"{where} is a list, and a list is a combo axis; axes may stand in "
            f"{', '.join(AXIS_SECTIONS)} and [[exit]] only -- a combo is one dataset."
        )
    if isinstance(value, dict):
        for key, inner in value.items():
            _walk_for_lists(inner, f"{where}.{key}")


class Section:
    """One table of the file, read key by key; whatever is left over is refused."""

    def __init__(self, raw: Any, where: str, *, required: bool = True) -> None:
        if raw is None and not required:
            raw = {}
        if not isinstance(raw, dict):
            raise SpecError(f"[{where}] is missing" if raw is None else f"{where} must be a table")
        self.raw = dict(raw)
        self.where = where

    def take(self, key: str, kind: type | tuple[type, ...], default: Any = ...) -> Any:
        if key not in self.raw:
            if default is ...:
                raise SpecError(f"{self.where}.{key} is required")
            return default
        value = self.raw.pop(key)
        kinds = kind if isinstance(kind, tuple) else (kind,)
        if float in kinds and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, kinds) or (isinstance(value, bool) and bool not in kinds):
            names = " or ".join(k.__name__ for k in kinds)
            raise SpecError(f"{self.where}.{key} must be {names}; got {value!r}")
        return value

    def choice(self, key: str, options: tuple[str, ...], default: Any = ...) -> str:
        value = self.take(key, str, default)
        if value not in options:
            raise SpecError(f"{self.where}.{key} is one of {', '.join(options)}; got {value!r}")
        return str(value)

    def done(self) -> None:
        if self.raw:
            raise SpecError(f"{self.where} has unknown keys: {', '.join(sorted(self.raw))}")


def _date(text: str, where: str) -> str:
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        raise SpecError(f"{where} is not a date (YYYY-MM-DD): {text!r}") from None


def _structure(s: Section) -> Structure:
    kind = s.choice("type", ("single", "vertical"))
    right = cast(Right, s.choice("right", ("C", "P")))
    moneyness = s.take("moneyness", float)
    built: Structure
    if kind == "single":
        side = s.choice("side", ("long", "short"))
        built = Single(right, 1 if side == "long" else -1, moneyness)
    else:
        built = Vertical(right, moneyness, s.take("width", float))
    s.done()
    return built


def _exit(raw: Any, where: str) -> ExitRule:
    s = Section(raw, where)
    kind = s.choice("type", ("take_profit", "stop_loss", "time"))
    rule: ExitRule
    if kind == "time":
        rule = TimeExit(s.take("dte", int))
    else:
        at = s.take("at", float)
        of = s.choice("of", OF)
        rule = TakeProfit(at, of) if kind == "take_profit" else StopLoss(at, of)  # type: ignore[arg-type]
    s.done()
    return rule


@dataclass(frozen=True)
class RunSpec:
    """A parsed strategy file: the data and engine knobs, and the parts."""

    config: RunConfig
    structure: Structure
    expiry: Expiry
    pacing: tuple[int, int]
    exits: tuple[ExitRule, ...]
    gate_spec: dict[str, Any]
    label: str | None = None
    path: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    #: The last in-sample session, when the file has a [split].
    split_at: dt.date | None = None

    @property
    def gated(self) -> bool:
        return bool(self.gate_spec.get("type", "none") != "none")

    def gate(self) -> Gate:
        if not self.gated:
            return AlwaysOpen()
        return IVRank(
            minimum=self.gate_spec["minimum"],
            lookback=self.gate_spec["lookback"],
            warmup=self.gate_spec["warmup"],
        )

    def strategy(self, gate: Gate | None = None) -> Built:
        """A **fresh** strategy every call (Decision 24); `gate` overrides the
        file's, which is how a gated run builds its null."""
        return Built(
            structure=self.structure,
            expiry=self.expiry,
            exits=self.exits,
            gate=self.gate() if gate is None else gate,
            pacing=Pacing(*self.pacing),
            tag=type(self.structure).__name__.lower(),
        )

    def engine(self, **overrides: Any) -> BacktestEngine:
        return self.config.engine(**overrides)

    def with_data(self, **changes: Any) -> RunSpec:
        """The same strategy over different data knobs (a CLI `--as-of`)."""
        return replace(self, config=replace(self.config, **changes))


def parse(raw: dict[str, Any], *, path: str | None = None) -> RunSpec:
    unknown = sorted(set(raw) - set(SECTIONS))
    if unknown:
        raise SpecError(f"unknown sections: {', '.join(unknown)} (known: {', '.join(SECTIONS)})")
    exits_raw = raw.get("exit", [])
    if not isinstance(exits_raw, list):
        raise SpecError("exits are [[exit]] tables, one per rule")
    for name in SECTIONS:
        if name != "exit" and name in raw:
            _walk_for_lists(raw[name], name)
    for i, rule in enumerate(exits_raw):
        _walk_for_lists(rule, f"exit[{i}]")

    label = raw.get("label")
    if label is not None and not isinstance(label, str):
        raise SpecError("label must be text")

    data = Section(raw.get("data"), "data")
    symbol = data.take("symbol", str).strip().upper()
    start = _date(data.take("start", str), "data.start")
    end = _date(data.take("end", str), "data.end")
    max_dte = data.take("max_dte", int)
    as_of = data.take("as_of", (str, dt.datetime), None)
    data.done()

    entry = Section(raw.get("entry"), "entry")
    window = Section(entry.take("dte", dict), "entry.dte")
    expiry = Expiry((window.take("min", int), window.take("max", int)))
    window.done()
    defaults = RunConfig(symbol, start, end)
    pacing = (
        entry.take("max_concurrent", int, defaults.max_concurrent),
        entry.take("spacing", int, defaults.spacing),
    )
    entry.done()

    gate = Section(raw.get("gate"), "gate", required=False)
    gate_kind = gate.choice("type", ("none", "iv_rank"), "none")
    gate_spec: dict[str, Any] = {"type": gate_kind}
    if gate_kind == "iv_rank":
        gate_spec["minimum"] = gate.take("minimum", float)
        gate_spec["lookback"] = gate.take("lookback", int, defaults.iv_lookback)
        gate_spec["warmup"] = gate.take("warmup", int, defaults.iv_warmup)
    gate.done()

    execution = Section(raw.get("execution"), "execution", required=False)
    book = Section(raw.get("book"), "book", required=False)
    pricing = Section(raw.get("pricing"), "pricing", required=False)
    rate = pricing.take("rate", float, defaults.rate)
    config = RunConfig(
        symbol=symbol,
        start=start,
        end=end,
        max_dte=max_dte,
        as_of=_as_of(as_of),
        haircut=execution.take("haircut", float, defaults.haircut),
        commission=execution.take("commission", float, defaults.commission),
        blackout=execution.take("blackout", float, None),
        cash=book.take("cash", float, defaults.cash),
        risk=book.take("risk", float, defaults.risk),
        cash_rate=book.take("cash_rate", float, None),
        rate=rate,
        dividend_yield=pricing.take("dividend_yield", float, defaults.dividend_yield),
        iv_rank=gate_spec.get("minimum"),
        iv_lookback=gate_spec.get("lookback", defaults.iv_lookback),
        iv_warmup=gate_spec.get("warmup", defaults.iv_warmup),
    )
    for section in (execution, book, pricing):
        section.done()

    split = Section(raw.get("split"), "split", required=False)
    split_at = None
    if "in_sample_end" in split.raw:
        split_at = dt.date.fromisoformat(
            _date(split.take("in_sample_end", str), "split.in_sample_end")
        )
        if not start < split_at.isoformat() < end:
            raise SpecError(f"split.in_sample_end {split_at} must fall inside {start} .. {end}")
    split.done()

    structure = _structure(Section(raw.get("structure"), "structure"))
    exits = tuple(_exit(rule, f"exit[{i}]") for i, rule in enumerate(exits_raw))
    spec = RunSpec(config, structure, expiry, pacing, exits, gate_spec, label, path, raw, split_at)
    try:
        spec.strategy()  # the build check: an exit measured against an infinite extreme
    except ValueError as exc:
        raise SpecError(str(exc)) from None
    return spec


def _as_of(value: str | dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    stamp = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)


def read(path: str | Path) -> dict[str, Any]:
    file = Path(path).expanduser()
    try:
        return tomllib.loads(file.read_text())
    except FileNotFoundError:
        raise SpecError(f"no strategy file at {file}") from None
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(f"{file} is not valid TOML: {exc}") from None


def load(path: str | Path) -> RunSpec:
    file = Path(path).expanduser()
    return parse(read(file), path=str(file))


# -- combos (vela Decision 32) -----------------------------------------------------


Path_ = tuple[str | int, ...]


def axes(raw: dict[str, Any]) -> dict[Path_, list[Any]]:
    """Every list standing where an axis may, by its path, in file order."""
    found: dict[Path_, list[Any]] = {}

    def walk(value: Any, path: Path_) -> None:
        if isinstance(value, list):
            if not value:
                raise SpecError(f"{_label(path)} is an empty list: an axis needs a value")
            found[path] = value
        elif isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, (*path, key))

    for name in AXIS_SECTIONS:
        if name in raw:
            walk(raw[name], (name,))
    for i, rule in enumerate(raw.get("exit", []) if isinstance(raw.get("exit"), list) else []):
        walk(rule, ("exit", i))
    return found


def _label(path: Path_) -> str:
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else part)
    return text


def _set(raw: dict[str, Any], path: Path_, value: Any) -> None:
    node: Any = raw
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = value


@dataclass(frozen=True)
class Cell:
    n: int
    values: dict[str, Any]
    spec: RunSpec


@dataclass(frozen=True)
class Combo:
    """A strategy file with lists in it: every cell of the grid, built up front."""

    cells: tuple[Cell, ...]
    axes: dict[str, list[Any]]
    label: str | None
    path: str | None
    raw: dict[str, Any]

    @property
    def split_at(self) -> dt.date:
        at = self.cells[0].spec.split_at
        assert at is not None  # parse_combo requires it
        return at


def parse_combo(raw: dict[str, Any], *, path: str | None = None) -> Combo:
    found = axes(raw)
    count = 1
    for axis_values in found.values():
        count *= len(axis_values)
    if count > MAX_CELLS:
        raise SpecError(f"{count} cells is more than {MAX_CELLS}: narrow an axis")
    split = raw.get("split")
    if not isinstance(split, dict) or "in_sample_end" not in split:
        raise SpecError(
            "a combo needs [split] in_sample_end = YYYY-MM-DD: choosing among cells is done "
            "in-sample, and out-of-sample is what is left to look at"
        )
    cells = []
    for n, combination in enumerate(itertools.product(*found.values())):
        cell_raw = copy.deepcopy(raw)
        for axis, value in zip(found, combination, strict=True):
            _set(cell_raw, axis, value)
        values = {_label(axis): value for axis, value in zip(found, combination, strict=True)}
        try:
            spec = parse(cell_raw, path=path)
        except SpecError as exc:
            # Every cell is built before any data loads: one that cannot run stops the lot.
            raise SpecError(f"cell {n} ({values}): {exc}") from None
        cells.append(Cell(n, values, spec))
    return Combo(
        tuple(cells),
        {_label(a): v for a, v in found.items()},
        raw.get("label") if isinstance(raw.get("label"), str) else None,
        path,
        raw,
    )
