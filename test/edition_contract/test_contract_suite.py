# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EditionContext conformance suite (R22, R23).

Asserts that an implementation of :class:`EditionContext` implements every
method of the ABC with the same signature (parameter names, kinds, defaults
and annotations) and the same return annotation, and that each method returns
a value of its annotated type when called.

The checks read the ABC at test time. There is no recorded snapshot and no
``contract_version`` bump check: when the ABC
gains a method, :func:`contract_violations` reports it until the stub (and
any companion run through this suite) implements it. Seam tasks that add
methods extend ``stub_companion.StubEditionContext`` in the same change.

Two introspection guards make the method set itself load-bearing: the stub,
``DefaultEditionContext`` and any installed companion must define exactly the
ABC's abstract methods (so a method removed from the ABC fails), and every
abstract method must be called by name in at least one test in this module
(so a method added to the ABC needs its own ``test_<method>`` case).
"""
from __future__ import annotations

import abc
import importlib
import importlib.util
import inspect
import os
import sys
import types
import typing
from typing import Any, Optional

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from neptune_memory.plugins import (  # noqa: E402
    DefaultEditionContext,
    EditionContext,
    CREDENTIAL_SESSION_KEYS,
    context_problems,
    credential_session,
    validate_agent_instructions,
    validate_app_extensions,
    validate_credential_session,
    validate_host_session,
    validate_host_tooling,
    validate_tool_catalog,
)

_MISSING = object()


def _load_stub():
    """Import the stub companion (absent until it is written)."""
    path = os.path.join(os.path.dirname(__file__), "stub_companion.py")
    spec = importlib.util.spec_from_file_location(
        "edition_contract_stub_companion", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # FileNotFoundError until written
    return module.StubEditionContext


def contract_methods(abc_cls: type) -> dict[str, Any]:
    """Public methods the contract defines, from the ABC and its bases.

    Covers every public function declared on ``abc_cls`` or an
    EditionContext ancestor, abstract or not, so a concrete default added to
    the ABC is checked too.
    """
    methods: dict[str, Any] = {}
    for klass in reversed(abc_cls.__mro__):
        if klass in (object, abc.ABC):
            continue
        for name, value in vars(klass).items():
            if name.startswith("_") or not inspect.isfunction(value):
                continue
            methods[name] = value
    return methods


def _hints(fn) -> dict[str, Any]:
    # Annotations are strings under ``from __future__ import annotations``;
    # resolve them in the defining module so ``Optional[str]`` written in two
    # modules compares equal.
    return typing.get_type_hints(fn)


def contract_violations(abc_cls: type, impl_cls: type) -> list[str]:
    """Every way ``impl_cls`` departs from ``abc_cls``'s method contract."""
    problems: list[str] = []
    for name, abc_fn in sorted(contract_methods(abc_cls).items()):
        impl_fn = getattr(impl_cls, name, _MISSING)
        if impl_fn is _MISSING or not callable(impl_fn):
            problems.append(f"{name}: missing")
            continue
        if getattr(impl_fn, "__isabstractmethod__", False):
            problems.append(f"{name}: not implemented (still abstract)")
            continue
        abc_sig = inspect.signature(abc_fn)
        impl_sig = inspect.signature(impl_fn)
        abc_params = [(p.name, p.kind, p.default)
                      for p in abc_sig.parameters.values()]
        impl_params = [(p.name, p.kind, p.default)
                       for p in impl_sig.parameters.values()]
        if abc_params != impl_params:
            problems.append(
                f"{name}: parameters {impl_params!r} != {abc_params!r}")
            continue
        abc_hints, impl_hints = _hints(abc_fn), _hints(impl_fn)
        for pname in abc_sig.parameters:
            if pname == "self":
                continue
            want = abc_hints.get(pname, _MISSING)
            got = impl_hints.get(pname, _MISSING)
            if want != got:
                problems.append(
                    f"{name}: parameter {pname!r} annotation {got!r} "
                    f"!= {want!r}")
        want_ret = abc_hints.get("return", _MISSING)
        got_ret = impl_hints.get("return", _MISSING)
        if want_ret is _MISSING:
            problems.append(f"{name}: ABC declares no return annotation")
        elif got_ret != want_ret:
            problems.append(
                f"{name}: return annotation {got_ret!r} != {want_ret!r}")
    return problems


def value_matches(value: Any, hint: Any) -> bool:
    """Whether a runtime value is an instance of a resolved type hint."""
    if hint is Any:
        return True
    if hint is None or hint is type(None):
        return value is None
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType):
        return any(value_matches(value, arg) for arg in typing.get_args(hint))
    if origin is not None:
        if not isinstance(value, origin):
            return False
        args = typing.get_args(hint)
        if origin is dict and len(args) == 2:
            return all(value_matches(k, args[0]) and value_matches(v, args[1])
                       for k, v in value.items())
        if origin in (list, set, frozenset) and len(args) == 1:
            return all(value_matches(v, args[0]) for v in value)
        return True
    return isinstance(value, hint)


def _call_with_defaults(instance, name: str):
    """Call a contract method; every current method takes only ``self``."""
    params = [p for p in inspect.signature(
        getattr(type(instance), name)).parameters.values()
        if p.name != "self"]
    required = [p.name for p in params if p.default is p.empty
                and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    if required:
        pytest.fail(f"{name}: stub call needs arguments {required}; extend "
                    f"_call_with_defaults with sample values")
    return getattr(instance, name)()


# --- the contract suite -------------------------------------------------


def test_stub_implements_every_abc_method_with_signature():
    stub_cls = _load_stub()
    assert issubclass(stub_cls, EditionContext)
    assert contract_methods(EditionContext), "ABC defines no methods"
    assert contract_violations(EditionContext, stub_cls) == []
    stub_cls()  # no abstract method left


def test_return_types_match_abc_annotations():
    stub = _load_stub()()
    for name, abc_fn in contract_methods(EditionContext).items():
        want = _hints(abc_fn)["return"]
        got = _call_with_defaults(stub, name)
        assert value_matches(got, want), (
            f"{name} returned {got!r}, not {want!r}")


def test_abc_method_missing_from_stub_fails():
    """Planted: an ABC method the stub lacks is reported as missing."""
    stub_cls = _load_stub()

    class PlantedContract(EditionContext):
        @abc.abstractmethod
        def planted_method(self, key: str) -> int:
            """A method no implementation has yet."""

    problems = contract_violations(PlantedContract, stub_cls)
    assert problems == ["planted_method: missing"]


def test_signature_drift_is_reported():
    """Planted: a changed parameter list or return type is caught."""
    stub_cls = _load_stub()

    class WrongParams(stub_cls):
        def credential_source(self, region: str) -> str:  # type: ignore[override]
            return "x"

    class WrongReturn(stub_cls):
        def identity_preflight(self, credentials_ok: bool = True
                               ) -> str:  # type: ignore[override]
            return ""

    class WrongDefault(EditionContext):
        @abc.abstractmethod
        def extra_mcp_servers(self, strict: bool = True) -> dict[str, Any]:
            """Same name, a parameter the stub does not take."""

    assert any(p.startswith("credential_source: parameters")
               for p in contract_violations(EditionContext, WrongParams))
    assert any(p.startswith("identity_preflight: return annotation")
               for p in contract_violations(EditionContext, WrongReturn))
    assert any(p.startswith("extra_mcp_servers: parameters")
               for p in contract_violations(WrongDefault, stub_cls))


def test_abstract_leftover_is_reported():
    """Planted: a subclass that never overrides a method is non-conforming."""

    class Partial(EditionContext):
        def credential_source(self) -> str:
            return "x"

    problems = contract_violations(EditionContext, Partial)
    assert "extra_mcp_servers: not implemented (still abstract)" in problems
    assert "identity_preflight: not implemented (still abstract)" in problems


def test_wrong_runtime_return_is_reported():
    assert value_matches(None, Optional[str])
    assert value_matches({"a": {}}, dict[str, Any])
    assert not value_matches(3, Optional[str])
    assert not value_matches({1: "x"}, dict[str, Any])
    assert not value_matches(["x"], dict[str, Any])


def test_default_edition_context_conforms():
    """The public implementation passes the same suite."""
    assert contract_violations(EditionContext, DefaultEditionContext) == []
    default = DefaultEditionContext()
    for name, abc_fn in contract_methods(EditionContext).items():
        assert value_matches(_call_with_defaults(default, name),
                             _hints(abc_fn)["return"]), name


# --- method-set guards ---------------------------------------------------
#
# contract_violations only walks the ABC, so a method deleted from the ABC
# disappears from every check above without a failure. The tests below close
# that gap by introspection (no recorded snapshot): the method
# set every implementation defines must equal the ABC's abstract set, and
# every abstract method must be called by name in at least one test here.


def abstract_methods(abc_cls: type) -> set[str]:
    """Names of the abstract methods ``abc_cls`` declares (or inherits)."""
    return set(abc_cls.__abstractmethods__)


def implementation_methods(impl_cls: type,
                           base: type = EditionContext) -> set[str]:
    """Public methods ``impl_cls`` defines below ``base`` in its MRO.

    Covers plain functions, staticmethods, classmethods and properties, so a
    method the ABC dropped is still seen when an implementation keeps it.
    """
    names: set[str] = set()
    for klass in impl_cls.__mro__:
        if klass is base or not issubclass(klass, base):
            continue
        for name, value in vars(klass).items():
            if name.startswith("_"):
                continue
            if isinstance(value, (staticmethod, classmethod, property)) \
                    or inspect.isfunction(value):
                names.add(name)
    return names


def _loaded_companions() -> list[tuple[str, type]]:
    """Installed ``neptune_memory.plugins`` companions, if any.

    The public build installs none; the internal build installs exactly one,
    which then runs through the same method-set guard as the stub.
    """
    from importlib.metadata import entry_points

    from neptune_memory.plugins import ENTRY_POINT_GROUP

    found = []
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        obj = ep.load()
        assert isinstance(obj, type) and issubclass(obj, EditionContext), (
            f"companion {ep.name!r} is not an EditionContext subclass")
        found.append((f"companion:{ep.name}", obj))
    return found


def _implementations() -> list[tuple[str, type]]:
    return ([("stub", _load_stub()),
             ("DefaultEditionContext", DefaultEditionContext)]
            + _loaded_companions())


def method_set_problems(abc_cls: type, impl_cls: type) -> list[str]:
    """How ``impl_cls``'s method set departs from ``abc_cls``'s abstract set."""
    want = abstract_methods(abc_cls)
    got = implementation_methods(impl_cls)
    problems = [f"{n}: not in the ABC" for n in sorted(got - want)]
    problems += [f"{n}: ABC method not implemented" for n in sorted(want - got)]
    return problems


def test_implementation_method_sets_equal_abc_abstract_set():
    """A method removed from (or added to) the ABC fails here."""
    assert abstract_methods(EditionContext), "ABC declares no abstract methods"
    for label, impl in _implementations():
        assert method_set_problems(EditionContext, impl) == [], label


def test_method_set_guard_catches_a_dropped_abc_method():
    """Planted: the live ABC minus one abstract method fails the stub's set."""
    stub_cls = _load_stub()
    dropped = sorted(abstract_methods(EditionContext))[0]
    # Same abstract methods as EditionContext, except ``dropped``.
    narrower = abc.ABCMeta("Narrower", (abc.ABC,), {
        name: abc.abstractmethod(getattr(EditionContext, name))
        for name in abstract_methods(EditionContext) - {dropped}})
    assert method_set_problems(narrower, stub_cls) == [
        f"{dropped}: not in the ABC"]


def _names_used(code: types.CodeType) -> set[str]:
    """Attribute and global names a code object (and nested code) uses."""
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _names_used(const)
    return names


def _calling_tests() -> dict[str, set[str]]:
    """For each test function in this module, the names its body uses."""
    module = sys.modules[__name__]
    return {name: _names_used(fn.__code__)
            for name, fn in vars(module).items()
            if name.startswith("test_") and inspect.isfunction(fn)}


def test_every_abstract_method_is_exercised_by_a_test():
    """A method added to the ABC needs a test that calls it by name."""
    used = _calling_tests()
    missing = sorted(m for m in abstract_methods(EditionContext)
                     if not any(m in names for names in used.values()))
    assert missing == [], (
        f"no conformance test calls {missing}; add a test_<method> case")


# --- per-method behaviour --------------------------------------------------
#
# One test per abstract method, calling it by name on the stub and on the
# public default, so the coverage guard above has a concrete caller and a
# removed method fails with AttributeError here.


def test_credential_source():
    for impl in (_load_stub()(), DefaultEditionContext()):
        value = impl.credential_source()
        assert isinstance(value, str) and value


def test_credential_hint():
    for impl in (_load_stub()(), DefaultEditionContext()):
        for profile in (None, "nm-profile"):
            value = impl.credential_hint(profile)
            assert isinstance(value, str) and value


def test_refresh_credentials():
    for impl in (_load_stub()(), DefaultEditionContext()):
        assert impl.refresh_credentials() is False
        assert impl.refresh_credentials("graph access") is False


def test_identity_preflight():
    want = dict[str, list[dict[str, Any]]]
    for impl in (_load_stub()(), DefaultEditionContext()):
        for credentials_ok in (True, False):
            value = impl.identity_preflight(credentials_ok)
            assert value_matches(value, want), value
            assert set(value) == {"checks", "human_steps"}, value
    # The public default runs no identity check (R22a): no rows, and no
    # step while credentials work.
    assert DefaultEditionContext().identity_preflight() == {
        "checks": [], "human_steps": []}


def test_extra_mcp_servers():
    for impl in (_load_stub()(), DefaultEditionContext()):
        assert value_matches(impl.extra_mcp_servers(), dict[str, Any])


# Contract 4 data methods: each answer must also pass the core's validator,
# which the loader runs at startup (a companion with a bad shape is refused).


def test_tool_catalog():
    want = dict[str, dict[str, Any]]
    stub = _load_stub()().tool_catalog()
    assert value_matches(stub, want) and stub
    assert validate_tool_catalog(stub) == []
    # Public default: no catalog; the interview offers detected servers.
    assert DefaultEditionContext().tool_catalog() == {}


def test_host_tooling():
    stub = _load_stub()().host_tooling()
    assert value_matches(stub, dict[str, Any]) and stub
    assert validate_host_tooling(stub) == []
    # Every documented callable is callable with its documented arguments.
    assert stub["discover_profile"]() == ""
    assert stub["preflight"]("fresh", {}) == []
    assert stub["ensure_credentials"]({}, {}) is True
    assert stub["create_checkout"]({}, "/tmp/ws", {}) is True
    # T272: the doctor's aws_credentials row is the edition's answer.
    answer = stub["credentials_check"]({}, "")
    assert set(answer) == {"ok", "detail"} and answer["ok"] in (True, False, None)
    assert isinstance(answer["detail"], str)
    assert validate_host_tooling(dict(stub, credentials_check="bin/x")) != []
    assert validate_host_tooling(dict(stub, credentials_check=lambda cfg: {})) != []
    # Public default: every key absent, i.e. the public install path.
    assert DefaultEditionContext().host_tooling() == {}


def test_agent_instructions():
    stub = _load_stub()().agent_instructions()
    assert value_matches(stub, dict[str, str]) and stub
    assert validate_agent_instructions(stub) == []
    assert DefaultEditionContext().agent_instructions() == {}


def test_app_extensions():
    stub = _load_stub()().app_extensions()
    assert value_matches(stub, dict[str, list[Any]]) and stub
    assert validate_app_extensions(stub) == []
    assert DefaultEditionContext().app_extensions() == {}


# Contract 5: the host session, validated where the server asks (it depends
# on the process environment, so the loader does not call it).


def test_host_session():
    want = typing.Optional[dict[str, str]]
    stub = _load_stub()().host_session()
    assert value_matches(stub, want) and stub
    assert validate_host_session(stub) == []
    # Public default: no host thread; the session file names the session.
    assert DefaultEditionContext().host_session() is None
    assert validate_host_session(None) == []


@pytest.mark.parametrize("answer, problem", [
    ("room/1", "not a dict"),
    ({"source": "x"}, "host_session.key"),
    ({"key": "room/1"}, "host_session.source"),
    ({"key": "a\nb", "source": "x"}, "host_session.key"),
    ({"key": "room/1", "source": "x", "warning": ""}, "host_session.warning"),
    ({"key": "room/1", "source": "x", "session": "s-1"}, "unknown key"),
])
def test_host_session_validator_rejects_bad_answers(answer, problem):
    problems = validate_host_session(answer)
    assert problems and any(problem in p for p in problems), problems


# Contract 6: the credential session file, a data attribute with a None
# default, validated at load (context_problems).


def test_credential_session():
    stub = _load_stub()()
    assert set(stub.credential_session) == set(CREDENTIAL_SESSION_KEYS)
    assert validate_credential_session(stub.credential_session) == []
    assert credential_session(stub) == stub.credential_session
    # Public default: no credential session file.
    assert DefaultEditionContext().credential_session is None
    assert credential_session(DefaultEditionContext()) == {}


@pytest.mark.parametrize("value, problem", [
    ("stub-session", "not a dict"),
    ({"path_part": "x", "child_env": []}, "keys must be exactly"),
    ({"path_part": "a/b", "child_env": [], "refresh_needs": "x"},
     "credential_session.path_part"),
    ({"path_part": "x", "child_env": ["1BAD"], "refresh_needs": "x"},
     "credential_session.child_env"),
    ({"path_part": "x", "child_env": [], "refresh_needs": "a\nb"},
     "credential_session.refresh_needs"),
])
def test_credential_session_validator_rejects_bad_values(value, problem):
    problems = validate_credential_session(value)
    assert problems and any(problem in p for p in problems), problems


def test_every_implementation_passes_the_load_time_validators():
    """What the loader checks at startup holds for every implementation."""
    for label, impl in _implementations():
        assert context_problems(impl()) == [], label


def test_stub_declares_the_core_contract():
    """The stub pins the contract in its own class body, at the core's
    value, so a contract bump that forgets the stub fails here."""
    from neptune_memory import plugins

    stub = _load_stub()
    assert stub.__dict__.get("contract_version") == plugins.CONTRACT_VERSION


def test_installed_swaps_the_context_and_restores_it():
    """stub_companion.installed() makes a context current for a block and
    restores the previous one on exit, also when the block raises."""
    from neptune_memory import plugins

    path = os.path.join(os.path.dirname(__file__), "stub_companion.py")
    spec = importlib.util.spec_from_file_location(
        "edition_contract_stub_companion", path)
    stub_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stub_module)

    before = plugins._current
    with stub_module.installed() as ctx:
        assert isinstance(ctx, stub_module.StubEditionContext)
        assert plugins.edition_context() is ctx
        assert plugins.credential_session(plugins.edition_context()) == \
            ctx.credential_session
    assert plugins._current is before

    other = DefaultEditionContext()
    with pytest.raises(RuntimeError):
        with stub_module.installed(other) as ctx:
            assert ctx is other and plugins._current is other
            raise RuntimeError("block failed")
    assert plugins._current is before
