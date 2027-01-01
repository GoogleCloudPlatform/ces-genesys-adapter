# Copyright 2025 Google LLC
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

"""Contract scenarios for a full call in `ces` mode.

Each scenario drives `GenesysWS` with a fake Genesys socket against a fake
CES BidiRunSession server on localhost, so the whole path (AudioHook
protocol, call session, pacer and CES WebSocket backend) is exercised
without network access or credentials. The same scenarios will run against
the Dialogflow backend once it exists.
"""

import asyncio
import base64
from collections.abc import Callable
import contextlib
import json
import os
import socket
import unittest
from unittest import mock

import pytest

from src import auth
from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import shutdown
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness

_AGENT_ID = "projects/test-proj/locations/us/apps/app-1"
_DEPLOYMENT_ID = f"{_AGENT_ID}/deployments/dep-1"
_CONVERSATION_ID = "11111111-2222-3333-4444-555555555555"
_DISCONNECT_EVENT = "sys.remote-call-disconnected"
_TIMEOUT_S = 5.0

FakeCesConnection = ces_server.FakeCesConnection
FakeCesServer = ces_server.FakeCesServer
FakeGenesysSocket = genesys_peer.FakeGenesysSocket


def _open_message(input_variables: dict[str, str], conv_id: str) -> dict:
    return {
        "version": "2",
        "type": "open",
        "seq": 1,
        "id": "genesys-session-1",
        "parameters": {
            "conversationId": conv_id,
            "inputVariables": input_variables,
            "media": [{"type": "audio", "format": "PCMU", "rate": 8000}],
        },
    }


def _is_event(name: str) -> Callable[[dict], bool]:
    return (
        lambda m: m.get("realtimeInput", {}).get("event", {}).get("event")
        == name
    )


def _unused_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"ws://127.0.0.1:{port}/ws/BidiRunSession/locations/"


async def _wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_TIMEOUT_S):
        while not condition():
            await asyncio.sleep(0.01)


class CesContractTest(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._stack = contextlib.AsyncExitStack()
        # websockets honors proxy env vars; keep loopback traffic direct.
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {"no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1"},
            )
        )
        provider = auth.auth_provider
        for name, value in (
            ("get_project_id", "test-proj"),
            ("get_token", "t"),
        ):
            self._stack.enter_context(
                mock.patch.object(
                    provider,
                    name,
                    new_callable=mock.AsyncMock,
                    return_value=value,
                )
            )
        self.genesys = FakeGenesysSocket()
        self.detached_tasks = detached_tasks.DetachedTaskTracker()
        self.open_calls = shutdown.OpenCallRegistry()
        self.handler = genesys_ws.GenesysWS(
            self.genesys,
            "adapter-uuid-1",
            deps=genesys_ws.GenesysDeps(
                detached_tasks=self.detached_tasks,
                open_calls=self.open_calls,
            ),
        )

    async def asyncTearDown(self):
        self.genesys.end()
        await asyncio.wait_for(self._handler_task, _TIMEOUT_S)
        if self.handler._teardown_task:  # pylint: disable=protected-access
            await asyncio.wait_for(
                self.handler._teardown_task,  # pylint: disable=protected-access
                _TIMEOUT_S,
            )
        await asyncio.wait_for(self.detached_tasks.drain(2.0), _TIMEOUT_S)
        await self._stack.aclose()

    def _use_backend_url(self, base_url: str) -> None:
        self._stack.enter_context(
            mock.patch.object(
                call_session.factory,
                "create_backend",
                lambda log_extra: ces_websocket.CesWebSocketBackend(
                    log_extra, base_url=base_url
                ),
            )
        )

    async def _start_call(
        self,
        server: FakeCesServer | None,
        input_variables: dict[str, str] | None = None,
        conv_id: str = _CONVERSATION_ID,
    ) -> None:
        self._use_backend_url(server.base_url if server else _unused_port_url())
        self._handler_task = asyncio.create_task(
            self.handler.handle_connection()
        )
        self.genesys.push(
            _open_message(
                input_variables or {"_deployment_id": _DEPLOYMENT_ID}, conv_id
            )
        )

    async def _wait_for_disconnect(self) -> dict:
        await _wait_until(lambda: self.genesys.messages("disconnect"))
        return self.genesys.messages("disconnect")[0]

    async def test_greeting_audio_and_agent_end_with_outputs(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.send_audio(1600)
            await ces.send(
                {
                    "endSession": {
                        "metadata": {
                            "params": {"disposition": "Resolved", "count": 2}
                        }
                    }
                }
            )
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(
                server, {"_deployment_id": _DEPLOYMENT_ID, "tier": "gold"}
            )
            disconnect = await self._wait_for_disconnect()

        ces = server.connections[0]
        self.assertEqual(
            ces.received[0]["config"]["session"],
            f"{_AGENT_ID}/sessions/{_CONVERSATION_ID}",
        )
        self.assertEqual(
            ces.received[0]["config"]["deployment"], _DEPLOYMENT_ID
        )
        self.assertEqual(
            ces.received[1],
            {
                "realtimeInput": {
                    "variables": {
                        "tier": "gold",
                        "adapterSessionId": "adapter-uuid-1",
                    }
                }
            },
        )
        self.assertTrue(_is_event("session_start")(ces.received[2]))
        self.assertEqual(len(self.genesys.messages("opened")), 1)
        self.assertEqual(self.genesys.audio_bytes(), 1600)
        self.assertEqual(
            disconnect["parameters"],
            {
                "reason": "completed",
                "outputVariables": {"disposition": "Resolved", "count": "2"},
            },
        )

    async def test_initial_message_is_sent_as_text(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(
                lambda m: "realtimeInput" in m and "text" in m["realtimeInput"]
            )
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(
                server,
                {"_agent_id": _AGENT_ID, "_initial_message": "hello agent"},
            )
            await _wait_until(
                lambda: server.connections
                and server.connections[0].closed.is_set()
            )

        received = server.connections[0].received
        self.assertNotIn("deployment", received[0]["config"])
        self.assertEqual(
            received[-1], {"realtimeInput": {"text": "hello agent"}}
        )
        self.assertFalse(any(_is_event("session_start")(m) for m in received))

    async def test_barge_in_discards_queued_audio(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.send_audio(24000)  # 3 s of agent audio.
            await ces.send({"interruptionSignal": {}})
            await ces.send({"endSession": {"metadata": {}}})
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            await self._wait_for_disconnect()

        # Only the 500 ms prime (and at most one paced send) went out, and
        # Genesys was told to discard what it had buffered (TC-5.1).
        self.assertLess(self.genesys.audio_bytes(), 12000)
        events = self.genesys.messages("event")
        self.assertEqual(
            events[0]["parameters"],
            {"entities": [{"type": "barge_in", "data": {}}]},
        )

    async def test_dtmf_is_forwarded(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(lambda m: m.get("realtimeInput", {}).get("dtmf"))
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            await _wait_until(lambda: self.genesys.messages("opened"))
            self.genesys.push(
                {
                    "type": "dtmf",
                    "seq": 2,
                    "id": "genesys-session-1",
                    "parameters": {"digit": "5"},
                }
            )
            await asyncio.wait_for(
                server.connections[0].closed.wait(), _TIMEOUT_S
            )

        self.assertIn(
            {"realtimeInput": {"dtmf": "5"}}, server.connections[0].received
        )

    async def test_caller_hangup_signals_ces_and_closes(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event(_DISCONNECT_EVENT))
            await ces.wait_for(lambda m: m == {"clientHalfClose": True})
            await ces.send({"endSession": {"metadata": {}}})
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            await _wait_until(lambda: self.genesys.messages("opened"))
            self.genesys.push(
                {"type": "close", "seq": 2, "id": "genesys-session-1"}
            )
            await _wait_until(lambda: self.genesys.messages("closed"))
            await asyncio.wait_for(
                server.connections[0].closed.wait(), _TIMEOUT_S
            )

        received = server.connections[0].received
        self.assertTrue(any(_is_event(_DISCONNECT_EVENT)(m) for m in received))
        self.assertIn({"clientHalfClose": True}, received)
        self.assertFalse(self.genesys.messages("disconnect"))

    async def test_goaway_reconnects_to_same_session(self):
        async def script(index: int, ces: FakeCesConnection) -> None:
            if index == 0:
                await ces.wait_for(_is_event("session_start"))
                await ces.send({"goAway": {}})
                await ces.closed.wait()
                return
            await ces.wait_for(lambda m: "config" in m)
            await ces.send_audio(800)
            await ces.send({"endSession": {"metadata": {"params": {"k": "v"}}}})
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            disconnect = await self._wait_for_disconnect()

        self.assertEqual(len(server.connections), 2)
        first, second = (c.received[0]["config"] for c in server.connections)
        self.assertEqual(first["session"], second["session"])
        self.assertNotIn("historicalContexts", second)
        self.assertEqual(disconnect["parameters"]["reason"], "completed")
        self.assertEqual(
            disconnect["parameters"]["outputVariables"], {"k": "v"}
        )

    async def test_unreachable_ces_disconnects_with_error(self):
        await self._start_call(None)

        disconnect = await self._wait_for_disconnect()

        self.assertEqual(disconnect["parameters"]["reason"], "error")
        self.assertEqual(
            disconnect["parameters"]["info"], "Agent session setup failed"
        )
        self.assertFalse(self.genesys.messages("opened"))

    async def test_probe_never_opens_a_backend(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.closed.wait()

        async with FakeCesServer(script) as server:
            await self._start_call(
                server, conv_id=genesys_ws.PROBE_CONVERSATION_ID
            )
            await _wait_until(lambda: self.genesys.messages("opened"))

        self.assertFalse(server.connections)

    async def test_resource_exhausted_close_maps_to_sys_error(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.connection.close(1011, "RESOURCE_EXHAUSTED: quota")

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            disconnect = await self._wait_for_disconnect()

        self.assertEqual(
            disconnect["parameters"],
            {
                "reason": "completed",
                "outputVariables": {"SYS_ERROR": "CES_RESOURCE_EXHAUSTED"},
            },
        )

    async def test_end_session_disconnects_without_waiting_for_ces(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.send({"endSession": {"metadata": {}}})
            await ces.closed.wait()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            loop = asyncio.get_running_loop()
            started = loop.time()
            disconnect = await self._wait_for_disconnect()
            elapsed_s = loop.time() - started
            # The adapter closes the CES socket itself (TC-7.1).
            await asyncio.wait_for(
                server.connections[0].closed.wait(), _TIMEOUT_S
            )

        self.assertEqual(disconnect["parameters"]["reason"], "completed")
        self.assertLess(elapsed_s, 2.0)

    async def test_close_without_end_session_disconnects(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.connection.close()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            disconnect = await self._wait_for_disconnect()

        self.assertEqual(
            disconnect["parameters"],
            {"reason": "error", "info": "Agent session setup failed"},
        )

    async def test_transient_open_failure_is_retried(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            await ces.closed.wait()

        async with FakeCesServer(script, reject_first=1) as server:
            await self._start_call(server)
            await _wait_until(lambda: self.genesys.messages("opened"))

        self.assertEqual(server.rejected, 1)
        self.assertEqual(len(server.connections), 1)

    async def test_pause_sends_silence_until_resumed(self):
        silence = base64.b64encode(b"\xff" * 160).decode()

        def is_silence(message: dict) -> bool:
            return message.get("realtimeInput", {}).get("audio") == silence

        async def script(_, ces: FakeCesConnection) -> None:
            await ces.closed.wait()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            await _wait_until(lambda: self.genesys.messages("opened"))
            self.genesys.push(
                {"type": "paused", "seq": 2, "id": "genesys-session-1"}
            )
            await asyncio.sleep(0.3)
            self.genesys.push(
                {"type": "resumed", "seq": 3, "id": "genesys-session-1"}
            )
            await asyncio.sleep(0.1)
            frames_at_resume = sum(
                map(is_silence, server.connections[0].received)
            )
            await asyncio.sleep(0.2)
            frames_later = sum(map(is_silence, server.connections[0].received))

        # About 15 frames in 300 ms; none after `resumed`.
        self.assertGreaterEqual(frames_at_resume, 10)
        self.assertEqual(frames_later, frames_at_resume)

    async def test_no_audio_after_closed(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.wait_for(_is_event("session_start"))
            for _ in range(10):
                await ces.send_audio(8000)
            await ces.closed.wait()

        async with FakeCesServer(script) as server:
            await self._start_call(server)
            await _wait_until(lambda: self.genesys.audio_bytes() > 0)
            self.genesys.push(
                {"type": "close", "seq": 2, "id": "genesys-session-1"}
            )
            await _wait_until(lambda: self.genesys.messages("closed"))
            await asyncio.sleep(0.6)  # Two pacer intervals.
            await asyncio.wait_for(
                server.connections[0].closed.wait(), _TIMEOUT_S
            )

        sent = self.genesys.sent
        closed_index = next(
            i
            for i, m in enumerate(sent)
            if isinstance(m, str) and json.loads(m)["type"] == "closed"
        )
        self.assertFalse(
            [m for m in sent[closed_index:] if isinstance(m, bytes)]
        )

    async def test_stereo_offer_accepts_external_channel_only(self):
        async def script(_, ces: FakeCesConnection) -> None:
            await ces.closed.wait()

        async with FakeCesServer(script) as server:
            self._use_backend_url(server.base_url)
            self._handler_task = asyncio.create_task(
                self.handler.handle_connection()
            )
            message = _open_message(
                {"_deployment_id": _DEPLOYMENT_ID}, _CONVERSATION_ID
            )
            message["parameters"]["media"] = [
                {
                    "type": "audio",
                    "format": "PCMU",
                    "channels": ["external", "internal"],
                    "rate": 8000,
                },
            ]
            self.genesys.push(message)
            await _wait_until(lambda: self.genesys.messages("opened"))

        opened = self.genesys.messages("opened")[0]
        self.assertEqual(
            opened["parameters"]["media"],
            [
                {
                    "type": "audio",
                    "format": "PCMU",
                    "channels": ["external"],
                    "rate": 8000,
                }
            ],
        )


def _apply_call_state_path(
    session: call_session.CallSession,
    *,
    path: tuple[call_session.CallState, ...],
    after_closed: call_session.CallState,
) -> dict[str, object]:
    results = [session.transition_state(step) for step in path]
    after = session.transition_state(after_closed)
    return {
        "valid_results": results,
        "after_closed_ok": after,
        "final_state": session.state,
    }


_CS = call_session.CallState
_VALID_STATE_PATHS = [
    ((_CS.ACTIVE, _CS.ROLLING, _CS.ACTIVE, _CS.ENDING, _CS.CLOSED), _CS.ACTIVE),
    ((_CS.ACTIVE, _CS.ROLLING, _CS.HANGING_UP, _CS.CLOSED), _CS.ROLLING),
    ((_CS.CLOSED,), _CS.OPENING),
]


@pytest.mark.parametrize("path,after_closed", _VALID_STATE_PATHS)
def test_call_state_rejects_illegal_transitions_after_closed(
    path, after_closed
):
    """Valid CallState transitions succeed; moves out of CLOSED are rejected."""
    clk = fake_clock.FakeClock()
    gdeps = genesys_ws.GenesysDeps(
        detached_tasks=detached_tasks.DetachedTaskTracker(clock=clk),
        clock=clk,
    )
    session = call_session.CallSession(
        genesys_ws.GenesysWS(FakeGenesysSocket(), "sess-state-1", deps=gdeps),
        "sess-state-1",
        deps=call_session.CallDeps(clock=clk),
    )
    actual = _apply_call_state_path(
        session, path=path, after_closed=after_closed
    )
    harness.verify_contract_terms(
        actual,
        expected={
            "valid_results": [True] * len(path),
            "after_closed_ok": False,
            "final_state": _CS.CLOSED,
        },
    )


if __name__ == "__main__":
    unittest.main()
