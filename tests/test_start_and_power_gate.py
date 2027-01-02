# =============================================================================
# HYDRA-UMC-BRIDGE-LASER - first reading, power gate and start errors
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""Regression tests: the announcement of an unsafe start, the gate on the laser power and the errors of the GPIO at start."""

from __future__ import annotations

import io
import json
import sqlite3
import tomllib
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from hydra_umc_sdk.bridge_contract import BridgeJob, CellState, JobPhase, MachineState, job_to_dict
from hydra_umc_sdk.job_intake import IdempotencyStore

from hydra_umc_bridge_laser import GpioSafetyLines, LaserMqttBridge, mqtt_transport, service
from hydra_umc_bridge_laser.events import INTERLOCK_OPEN_TOPIC

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "deploy" / "bridge-laser.example.toml"


class Line:
    def __init__(self, value=True):
        self.value = value

    def read(self):
        return self.value


class Controller:
    def __init__(self, power):
        self.power = power

    def __call__(self):
        return "Idle"

    def last_report(self):
        return mock.Mock(state="Idle", spindle_speed=self.power, feed_rate=0.0)


def bridge(door=True, controller=lambda: "Idle", **keywords):
    return LaserMqttBridge(GpioSafetyLines(Line(), Line(door), Line()), controller, lambda: CellState.READY, **keywords)


def ask(target, phase=JobPhase.PROCESS):
    job = BridgeJob("j1", "k1", "cell", phase, MachineState.IDLE, {})
    return json.loads(target.handle_message(f"{mqtt_transport.TOPIC_PREFIX}cmd/job", json.dumps(job_to_dict(job)).encode())[0].payload)


class FirstReadingTests(unittest.TestCase):
    def test_a_cell_that_is_unsafe_at_start_is_announced_once(self):
        target = bridge(door=False)
        self.assertIn(INTERLOCK_OPEN_TOPIC, [publish.topic for publish in target.start_publishes()])
        self.assertEqual([publish.topic for publish in target.start_publishes()][1:], [])

    def test_the_service_publishes_the_first_reading_when_it_connects(self):
        client = mock.Mock()

        def connected(*arguments, on_connected=None, **keywords):
            on_connected(client)
            return client

        with mock.patch.object(mqtt_transport, "open_bridge_client", side_effect=connected):
            mqtt_transport.run_forever(bridge(door=False), "127.0.0.1")
        self.assertIn(INTERLOCK_OPEN_TOPIC, [call.args[0] for call in client.publish.call_args_list])


class PowerGateTests(unittest.TestCase):
    def test_a_programmed_power_keeps_the_cell_closed(self):
        answer = ask(bridge(controller=Controller(300.0)))
        self.assertFalse(answer["allowed"])
        self.assertIn("laser power", answer["reason"])

    def test_the_switch(self):
        self.assertTrue(ask(bridge(controller=Controller(0.0)))["allowed"])
        self.assertTrue(ask(bridge(controller=Controller(300.0), laser_power_gate="off"))["allowed"])
        self.assertTrue(ask(bridge())["allowed"])
        self.assertFalse(ask(bridge(laser_power_gate="required"))["allowed"])

    def test_the_file_sets_it_and_refuses_an_unknown_word(self):
        data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(service.parse_config(data).laser_power_gate, "when_known")
        data["gate"] = {"laser_power": "sometimes"}
        with self.assertRaises(service.ConfigError):
            service.parse_config(data)


class BrokenStore(IdempotencyStore):
    def remember(self, *arguments, **keywords):
        raise sqlite3.OperationalError("database is locked")


class AbortAnswerTests(unittest.TestCase):
    def test_an_abort_is_answered_when_the_store_cannot_be_written(self):
        answer = ask(bridge(idempotency=BrokenStore(":memory:")), JobPhase.ABORT)
        self.assertIn("nothing was stopped", answer["reason"])


class StartErrorTests(unittest.TestCase):
    def test_a_misspelt_bias_is_a_configuration_error(self):
        data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
        data["gpio"]["key"]["bias"] = "pull_up"
        with self.assertRaises(service.ConfigError):
            service.parse_config(data)

    def test_a_line_that_is_taken_is_a_message_and_not_a_traceback(self):
        errors = io.StringIO()
        with mock.patch.object(service, "build_bridge", side_effect=OSError("device or resource busy")), redirect_stderr(errors):
            code = service.main(["--config", str(EXAMPLE)])
        self.assertEqual(code, 3)
        self.assertIn("gpio.chip", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
