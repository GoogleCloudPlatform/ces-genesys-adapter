# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Invariant and concurrency edge-case tests for `CallSession`."""

# pylint: disable=protected-access

import types

import pytest

from src import call_session
from src import genesys_ws
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness

_S = call_session.CallState


def _make_session(
    *, setup_path: tuple[call_session.CallState, ...] = ()
) -> call_session.CallSession:
    clk = fake_clock.FakeClock()
    bdeps = ces_websocket.CesBackendDeps(
        connect=ces_server.RefusingCesConnect(),
        auth_client=ces_server.FakeCesAuthClient(),
        clock=clk,
    )
    deps = call_session.CallDeps(
        backend_factory=lambda le: ces_websocket.CesWebSocketBackend(
            le, deps=bdeps
        ),
        clock=clk,
    )
    link = genesys_ws.GenesysWS(genesys_peer.FakeGenesysSocket(), "sess-1")
    session = call_session.CallSession(link, "sess-1", deps=deps)
    for step in setup_path:
        assert session.transition_state(step)
    return session


_ILLEGAL_MOVES = [
    ((), _S.ROLLING),
    ((), _S.OPENING),
    ((_S.ACTIVE,), _S.CLOSED),
    ((_S.ACTIVE,), _S.OPENING),
    ((_S.ACTIVE,), _S.ACTIVE),
    ((_S.ACTIVE, _S.ROLLING), _S.OPENING),
    ((_S.ACTIVE, _S.ROLLING), _S.CLOSED),
    ((_S.ACTIVE, _S.ROLLING), _S.ROLLING),
    ((_S.ACTIVE, _S.ENDING), _S.HANGING_UP),
    ((_S.ACTIVE, _S.ENDING), _S.ACTIVE),
    ((_S.ACTIVE, _S.ENDING), _S.ENDING),
    ((_S.ACTIVE, _S.HANGING_UP), _S.ENDING),
    ((_S.ACTIVE, _S.HANGING_UP), _S.ACTIVE),
    ((_S.ACTIVE, _S.HANGING_UP), _S.HANGING_UP),
]


@pytest.mark.parametrize("setup_path,target", _ILLEGAL_MOVES)
def test_call_state_rejects_illegal_non_closed_transitions_and_self_moves(
    setup_path, target
):
    """Illegal non-CLOSED moves and self-moves fail without mutating state."""
    session = _make_session(setup_path=setup_path)
    moved = session.transition_state(target)
    harness.verify_contract_terms(
        {"moved": moved, "state": session.state},
        expected={"moved": False, "state": (setup_path or (_S.OPENING,))[-1]},
    )


def test_call_state_property_is_read_only():
    """Direct writes to `session.state` raise `AttributeError`."""
    session = _make_session()
    with pytest.raises(AttributeError):
        session.state = _S.CLOSED


_INVALID_END_RECORDS = [
    {"cause": "unknown_cause"},
    {"cause": "backend_error", "sys_error": "UNKNOWN_SYS_ERROR"},
    {"cause": "agent_end", "end_kind": "unknown_kind"},
    {"cause": "caller_close", "end_kind": "end"},
    {"cause": "duration_limit", "sys_error": base.SYS_ERROR_INSTANCE_SHUTDOWN},
    {
        "cause": "instance_shutdown",
        "sys_error": base.SYS_ERROR_CALL_DURATION_LIMIT,
    },
    {"cause": "probe", "code": "1000"},
    {"cause": "probe", "sys_error": base.SYS_ERROR_INSTANCE_SHUTDOWN},
    {"cause": "backend_error", "code": ""},
]


@pytest.mark.parametrize("kwargs", _INVALID_END_RECORDS)
def test_call_end_record_enforces_cause_sys_error_and_end_kind_invariants(
    kwargs,
):
    """CallEndRecord rejects invalid causes, pairings, probe codes, empty."""
    with pytest.raises(ValueError):
        call_session.CallEndRecord(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cause": "agent_end", "end_kind": "transfer"},
        {
            "cause": "duration_limit",
            "sys_error": base.SYS_ERROR_CALL_DURATION_LIMIT,
        },
        {"cause": "probe"},
    ],
)
def test_call_end_record_accepts_valid_combinations(kwargs):
    """CallEndRecord constructs cleanly for valid cause/field combinations."""
    record = call_session.CallEndRecord(**kwargs)
    harness.verify_contract_terms(
        {"cause": record.cause, "end_kind": record.end_kind},
        expected={"cause": kwargs["cause"], "end_kind": kwargs.get("end_kind")},
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"duration_ms": -1, "setup_ms": 0, "agent_idle_ms": 0},
        {"duration_ms": 0, "setup_ms": -1, "agent_idle_ms": 0},
        {"duration_ms": 0, "setup_ms": 0, "agent_idle_ms": -1},
    ],
)
def test_call_end_metrics_rejects_negative_values(kwargs):
    """_CallEndMetrics rejects negative timing fields with ValueError."""
    with pytest.raises(ValueError):
        call_session._CallEndMetrics(**kwargs)


def test_ces_session_id_prefers_backend_ces_session_id_attribute():
    """`ces_session_id` returns a backend's explicit `ces_session_id` first."""
    backend = types.SimpleNamespace(
        mode="ces", agent_session_id="agent-1", ces_session_id="ces-explicit"
    )
    link = genesys_ws.GenesysWS(genesys_peer.FakeGenesysSocket(), "sess-1")
    session = call_session.CallSession(link, "sess-1", backend=backend)
    harness.verify_contract_terms(
        {
            "ces_id": session.ces_session_id,
            "agent_id": session.agent_session_id,
        },
        expected={"ces_id": "ces-explicit", "agent_id": "agent-1"},
    )
