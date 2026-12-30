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

"""Contract tests for first-socket unconfirmed closes and CES rollover."""

import pytest

from src.backends import base
from tests.fakes import harness

_QUOTA = base.SYS_ERROR_RESOURCE_EXHAUSTED


async def _run_close_on_config(*, code: int, reason: str):
    h = harness.AdapterTestHarness.ces_default().close_first_socket(
        code, reason, when="config"
    )
    async with h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        return {**h.call_outcome(), "connect_calls": h.connect_calls}, h.logs


async def _run_close_after_opened(*, code: int, reason: str):
    h = harness.AdapterTestHarness.ces_default().close_first_socket(
        code, reason, when="after_opened"
    )
    async with h:
        await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        h.trigger_first_close()
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        return {**h.call_outcome(), "connect_calls": h.connect_calls}, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(1006, ""), (1011, "UNAVAILABLE")])
async def test_first_socket_config_1006_and_1011_end_no_second_socket(
    code, reason
):
    """Unconfirmed 1006/unavailable 1011 during config end without retry."""
    out, logs = await _run_close_on_config(code=code, reason=reason)
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="setup_error",
        end_code=str(code),
        end_sys_error=None,
        readiness_events=1,
        readiness_errors=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(1006, ""), (1011, "UNAVAILABLE")])
async def test_first_socket_unconfirmed_1006_and_1011_end_no_second_socket(
    code, reason
):
    """Unconfirmed 1006/unavailable 1011 after opened end without retry."""
    out, logs = await _run_close_after_opened(code=code, reason=reason)
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="backend_error",
        end_code=str(code),
        end_sys_error=None,
        readiness_events=2,
        readiness_errors=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_first_socket_config_quota_1011_maps_to_resource_exhausted():
    """Quota 1011 during config maps to CES_RESOURCE_EXHAUSTED, no retry."""
    out, logs = await _run_close_on_config(
        code=1011, reason="RESOURCE_EXHAUSTED: quota"
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": _QUOTA},
        end_cause="setup_error",
        end_code="1011",
        end_sys_error=_QUOTA,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_first_socket_unconfirmed_quota_1011_maps_to_resource_exhausted():
    """Quota 1011 after opened maps to CES_RESOURCE_EXHAUSTED, no retry."""
    out, logs = await _run_close_after_opened(
        code=1011, reason="RESOURCE_EXHAUSTED: quota"
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": _QUOTA},
        end_cause="backend_error",
        end_code="1011",
        end_sys_error=_QUOTA,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1007, 1000])
async def test_first_socket_unconfirmed_1007_and_1000_fail_setup_info(code):
    """Unconfirmed first-socket 1007/1000 fail with setup-failed info."""
    out, logs = await _run_close_after_opened(code=code, reason="bad")
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="backend_error",
        end_code=str(code),
        end_sys_error=None,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)
