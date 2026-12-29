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

"""Shared wire-level fakes, clock, telemetry capture, and test harness."""

from tests.fakes.ces_server import CesScript
from tests.fakes.ces_server import FakeCesConnection
from tests.fakes.ces_server import FakeCesServer
from tests.fakes.clock import FakeClock
from tests.fakes.genesys_peer import FakeGenesysSocket
from tests.fakes.harness import AdapterTestHarness
from tests.fakes.harness import ANY
from tests.fakes.harness import Checkpoint
from tests.fakes.harness import HarnessConfig
from tests.fakes.harness import StepContract
from tests.fakes.telemetry import CapturedEvent
from tests.fakes.telemetry import LogCapture

__all__ = [
    "ANY",
    "AdapterTestHarness",
    "CapturedEvent",
    "CesScript",
    "Checkpoint",
    "FakeCesConnection",
    "FakeCesServer",
    "FakeClock",
    "FakeGenesysSocket",
    "HarnessConfig",
    "LogCapture",
    "StepContract",
]
