"""Row mapping (no database needed)."""

# No "from __future__ import annotations" here: TypedDict cannot see
# NotRequired[] in string annotations before Python 3.14.
import dataclasses
import enum
import uuid
from decimal import Decimal
from typing import Any, NamedTuple, NotRequired, TypedDict

import attrs
import pydantic
import pytest

from poseidon import MappingError, register_scalar_type
from poseidon.mapping import make_row_maker


@dataclasses.dataclass(frozen=True)
class Computer:
    name: str
    ip: str
    public: bool = False


class ComputerTuple(NamedTuple):
    name: str
    ip: str
    public: bool = False


class ComputerDict(TypedDict):
    name: str
    ip: str
    public: NotRequired[bool]


@attrs.frozen
class ComputerAttrs:
    name: str
    ip: str
    public: bool = False


class ComputerModel(pydantic.BaseModel):
    name: str
    ip: str
    public: bool = False


class Plain:
    def __init__(self, name: str, ip: str, *, public: bool = False) -> None:
        self.name, self.ip, self.public = name, ip, public


class Color(enum.Enum):
    RED = "red"


def build(cls: Any, names: tuple[str, ...], row: tuple[Any, ...]) -> Any:
    return make_row_maker(cls, names)(row)


@pytest.mark.parametrize("cls", [Computer, ComputerTuple, ComputerAttrs, ComputerModel, Plain])
def test_record_types_by_name(cls: type) -> None:
    obj = build(cls, ("ip", "name"), ("10.0.0.1", "front"))
    assert (obj.name, obj.ip, obj.public) == ("front", "10.0.0.1", False)


@pytest.mark.parametrize("cls", [Computer, ComputerTuple, ComputerAttrs, ComputerModel, Plain])
def test_record_types_all_fields(cls: type) -> None:
    obj = build(cls, ("name", "ip", "public"), ("front", "10.0.0.1", True))
    assert (obj.name, obj.ip, obj.public) == ("front", "10.0.0.1", True)


def test_typeddict() -> None:
    assert build(ComputerDict, ("name", "ip"), ("a", "b")) == {"name": "a", "ip": "b"}


def test_dict_and_tuple() -> None:
    assert build(dict, ("a", "b"), (1, 2)) == {"a": 1, "b": 2}
    assert build(tuple, ("a", "a"), (1, 2)) == (1, 2)


@pytest.mark.parametrize(
    ("cls", "value"),
    [
        (int, 42),
        (str, "x"),
        (bool, True),
        (Decimal, Decimal("1.5")),
        (uuid.UUID, uuid.UUID(int=1)),
        (Color, Color.RED),
        (list, [1, 2]),
    ],
)
def test_scalars(cls: type, value: Any) -> None:
    assert build(cls, ("v",), (value,)) == value


def test_scalar_needs_one_column() -> None:
    with pytest.raises(MappingError, match="exactly one column"):
        make_row_maker(int, ("a", "b"))


def test_register_scalar_type() -> None:
    class Point:
        def __init__(self, x: float, y: float) -> None:
            self.x, self.y = x, y

    point = Point(1, 2)
    with pytest.raises(MappingError):
        make_row_maker(Point, ("geom",))
    register_scalar_type(Point)
    assert build(Point, ("geom",), (point,)) is point


def test_missing_and_unexpected_columns() -> None:
    with pytest.raises(MappingError) as info:
        make_row_maker(Computer, ("computer_id", "name"))
    message = str(info.value)
    assert "missing required field(s): ip" in message
    assert "unexpected column(s): computer_id" in message
    assert "Computer" in message


def test_typeddict_missing_required_key() -> None:
    with pytest.raises(MappingError, match="missing required field"):
        make_row_maker(ComputerDict, ("name",))


def test_duplicate_columns() -> None:
    with pytest.raises(MappingError, match="duplicate column"):
        make_row_maker(dict, ("id", "id"))


def test_unnamed_column_hint() -> None:
    with pytest.raises(MappingError, match="name computed columns with AS"):
        make_row_maker(Computer, ("name", "ip", "?column?"))


def test_var_kwargs_accepts_any_column() -> None:
    class Loose:
        def __init__(self, name: str, **extra: Any) -> None:
            self.name, self.extra = name, extra

    obj = build(Loose, ("name", "foo", "weird name"), ("n", 1, 2))
    assert obj.name == "n"
    assert obj.extra == {"foo": 1, "weird name": 2}


def test_positional_only_parameter_is_rejected() -> None:
    class Positional:
        def __init__(self, a: int, /) -> None:
            self.a = a

    with pytest.raises(MappingError, match="positional-only"):
        make_row_maker(Positional, ("a",))


def test_dataclass_initvar_and_kw_only() -> None:
    @dataclasses.dataclass
    class WithInitVar:
        name: str
        scale: dataclasses.InitVar[int]
        size: int = dataclasses.field(init=False, default=0)
        tag: str = dataclasses.field(default="", kw_only=True)

        def __post_init__(self, scale: int) -> None:
            self.size = len(self.name) * scale

    obj = build(WithInitVar, ("tag", "name", "scale"), ("t", "abc", 2))
    assert (obj.name, obj.size, obj.tag) == ("abc", 6, "t")
    with pytest.raises(MappingError, match="unexpected column"):
        make_row_maker(WithInitVar, ("name", "scale", "size"))


def test_pydantic_validates() -> None:
    with pytest.raises(pydantic.ValidationError):
        build(ComputerModel, ("name", "ip"), ("a", None))


def test_makers_are_cached() -> None:
    assert make_row_maker(Computer, ("name", "ip")) is make_row_maker(Computer, ("name", "ip"))
    assert make_row_maker(Computer, ("name", "ip")) is not make_row_maker(Computer, ("ip", "name"))


def test_not_a_class() -> None:
    with pytest.raises(MappingError, match="expected a class"):
        make_row_maker(Computer(name="a", ip="b"), ("name",))
