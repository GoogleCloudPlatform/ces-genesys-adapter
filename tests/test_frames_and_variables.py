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

"""Tests for frame translation, payload flattening, and output variable caps."""

import json

import pytest

from src.backends import base


def _exact_payload_for_bytes(target_bytes: int) -> dict[str, str]:
    """Builds a two-entry map whose UTF-8 JSON size equals `target_bytes`."""
    base_map = {"transfer_phone_number": "+15550100", "filler": ""}
    overhead = len(json.dumps(base_map).encode("utf-8"))
    return {
        "transfer_phone_number": "+15550100",
        "filler": "x" * (target_bytes - overhead),
    }


def test_flatten_prefers_upper_telephony_payload_over_lower_and_params():
    """Uppercase TELEPHONY_PAYLOAD overrides colliding params and drops keys."""
    params = {
        "shared": "from_params",
        "kept": "yes",
        "TELEPHONY_PAYLOAD": {"shared": "from_upper", "upper_only": 1},
        "telephonyPayload": {"shared": "from_lower", "lower_only": 2},
    }
    flattened = base.flatten_telephony_payload(params)
    assert flattened == {"shared": "from_upper", "kept": "yes", "upper_only": 1}


def test_flatten_falls_back_to_lowercase_when_uppercase_not_dict():
    """Non-dict TELEPHONY_PAYLOAD falls back to dict telephonyPayload."""
    params = {
        "shared": "from_params",
        "TELEPHONY_PAYLOAD": "not-a-dict",
        "telephonyPayload": {"shared": "from_lower", "added": True},
    }
    flattened = base.flatten_telephony_payload(params)
    assert flattened == {"shared": "from_lower", "added": True}


def test_flatten_handles_empty_or_non_dict_payloads_cleanly():
    """Missing or non-dict telephony payloads preserve remaining params."""
    params = {
        "kept": "value",
        "TELEPHONY_PAYLOAD": ["ignored"],
        "telephonyPayload": 42,
    }
    flattened = base.flatten_telephony_payload(params)
    assert flattened == {"kept": "value"}


def test_encode_output_variables_puts_transfer_targets_first_as_json():
    """Transfer targets precede remaining keys and non-strings JSON-encode."""
    raw = {
        "z_custom": {"nested": 1},
        "PHONE_GATEWAY_TRANSFER": {"target": "gw"},
        "count": 3,
        "transfer_phone_number": "+15551234",
        "telephonyTransferCall": {"phone": "+15559999"},
        "transfer_sip_uri": "sip:agent@example.com",
    }
    kept, dropped = base.encode_output_variables(raw)
    assert list(kept.keys()) == [
        "transfer_phone_number",
        "transfer_sip_uri",
        "telephonyTransferCall",
        "PHONE_GATEWAY_TRANSFER",
        "z_custom",
        "count",
    ]
    assert kept == {
        "transfer_phone_number": "+15551234",
        "transfer_sip_uri": "sip:agent@example.com",
        "telephonyTransferCall": '{"phone": "+15559999"}',
        "PHONE_GATEWAY_TRANSFER": '{"target": "gw"}',
        "z_custom": '{"nested": 1}',
        "count": "3",
    }
    assert dropped == []


def test_encode_output_variables_at_exact_32kib_boundary_keeps_all():
    """Exact 32,768-byte UTF-8 JSON object retains all entries without drop."""
    raw = _exact_payload_for_bytes(base.MAX_OUTPUT_VARIABLES_BYTES)
    kept, dropped = base.encode_output_variables(raw)
    assert (
        len(json.dumps(kept).encode("utf-8")) == base.MAX_OUTPUT_VARIABLES_BYTES
    )
    assert kept == raw
    assert dropped == []


def test_encode_output_variables_past_32kib_drops_entry_and_tail_whole():
    """Payload past 32 KiB drops overflowing entry and all later entries."""
    raw = _exact_payload_for_bytes(base.MAX_OUTPUT_VARIABLES_BYTES + 1) | {
        "tiny_tail": "a"
    }
    kept, dropped = base.encode_output_variables(raw)
    assert kept == {"transfer_phone_number": "+15550100"}
    assert dropped == ["filler", "tiny_tail"]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"liveAgentHandoff": {}}, "handoff"),
        ({"LIVE_AGENT_HANDOFF": {"queue": "billing"}}, "handoff"),
        (
            {"liveAgentHandoff": {}, "telephonyTransferCall": {"n": "1"}},
            "handoff",
        ),
        ({"telephonyTransferCall": {"phone_number": "+1555"}}, "transfer"),
        ({"PHONE_GATEWAY_TRANSFER": {"sip_uri": "sip:a@b"}}, "transfer"),
        ({"plain": "value"}, "end"),
        ({"liveAgentHandoff": None}, "end"),
        ({}, "end"),
    ],
)
def test_classify_ces_end_kind_unit_cases(params, expected):
    """Maps handoff, transfer, and plain endSession params to end_kind."""
    result = base.classify_ces_end_kind(params)
    assert result == expected
