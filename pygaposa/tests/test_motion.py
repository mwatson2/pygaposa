"""Tests for the inferred motion state machine on Motor.

The machine is driven by two events: commands issued through the library
(Motor.onCommandIssued) and state transitions observed from the cloud
(Motor.update). Time is faked by patching pygaposa.model.monotonic_time.
"""

import pytest

import pygaposa.model
from pygaposa.api import GaposaApi
from pygaposa.api_types import Channel, Command, GroupInfo
from pygaposa.devicebase import DeviceBase
from pygaposa.group import Group
from pygaposa.model import Motion
from pygaposa.motor import MotorImpl

TRAVEL = 60.0


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(pygaposa.model, "monotonic_time", lambda: fake.now)
    return fake


@pytest.fixture
def device(mocker):
    device = mocker.Mock(spec=DeviceBase)
    device.api = mocker.Mock(spec=GaposaApi)
    # Swallow fire-and-forget coroutines without running them so tests
    # using waitForUpdate=False don't leak un-awaited coroutine warnings.
    device.createBackgroundTask = lambda coro: coro.close()
    return device


def channel_info(state: str) -> Channel:
    return {
        "Name": "Test Motor",
        "State": state,
        "StatusCode": 0,
        "HomeRunning": False,
        "HomePercent": 0,
        "HomePaused": False,
        "Location": "Living Room",
        "Icon": "motor_icon",
    }


def make_motor(device, state: str) -> MotorImpl:
    return MotorImpl(device, "1", channel_info(state))


def observe(motor: MotorImpl, state: str) -> None:
    """Apply a cloud update reporting ``state``."""
    motor.update(channel_info(state))


class TestMotionStateMachine:
    def test_initial_state(self, clock, device):
        motor = make_motor(device, "UP")
        assert motor.motion is Motion.STOPPED
        assert motor.position == "UP"

    def test_initial_state_stop_means_unknown_position(self, clock, device):
        motor = make_motor(device, "STOP")
        assert motor.motion is Motion.STOPPED
        assert motor.position is None

    def test_up_when_idle_at_up_is_noop(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.UP)
        assert motor.motion is Motion.STOPPED
        assert motor.position == "UP"

    def test_down_starts_closing(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        assert motor.motion is Motion.CLOSING
        assert motor.position is None

    def test_confirmed_command_keeps_motion_until_deadline(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        observe(motor, "DOWN")  # cloud confirms command receipt
        assert motor.motion is Motion.CLOSING
        clock.advance(TRAVEL + 1)
        assert motor.motion is Motion.STOPPED
        assert motor.position == "DOWN"

    def test_motion_window_expiry_without_update_falls_back_to_state(
        self, clock, device
    ):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        clock.advance(TRAVEL + 1)
        assert motor.motion is Motion.STOPPED
        # No cloud update arrived; falls back to the (stale) cloud state.
        assert motor.position == "UP"

    def test_stale_observation_is_ignored(self, clock, device):
        # Pre-command state STOP; the first post-command poll can return
        # the same STOP. That reading is stale, not an external stop.
        motor = make_motor(device, "STOP")
        motor.onCommandIssued(Command.UP)
        observe(motor, "STOP")
        assert motor.motion is Motion.OPENING

    def test_external_stop_after_confirmation_cancels_motion(self, clock, device):
        # The scenario from the core PR review: open from HA, then a stop
        # in RollApp. The entity must not keep reporting OPENING until the
        # travel window expires.
        motor = make_motor(device, "DOWN")
        motor.onCommandIssued(Command.UP)
        observe(motor, "UP")  # our command confirmed
        assert motor.motion is Motion.OPENING
        observe(motor, "STOP")  # external stop observed
        assert motor.motion is Motion.STOPPED
        assert motor.position is None

    def test_external_stop_before_confirmation_cancels_motion(self, clock, device):
        motor = make_motor(device, "DOWN")
        motor.onCommandIssued(Command.UP)
        # STOP differs from both the pre-command state (DOWN) and the
        # expected state (UP): a genuine external transition.
        observe(motor, "STOP")
        assert motor.motion is Motion.STOPPED
        assert motor.position is None

    def test_external_command_reverses_motion(self, clock, device):
        motor = make_motor(device, "DOWN")
        motor.onCommandIssued(Command.UP)
        observe(motor, "UP")
        observe(motor, "DOWN")  # external close while we believed opening
        assert motor.motion is Motion.CLOSING

    def test_external_open_observed_while_idle(self, clock, device):
        motor = make_motor(device, "DOWN")
        observe(motor, "UP")
        assert motor.motion is Motion.OPENING
        clock.advance(TRAVEL + 1)
        assert motor.motion is Motion.STOPPED
        assert motor.position == "UP"

    def test_stop_mid_travel(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        motor.onCommandIssued(Command.STOP)
        assert motor.motion is Motion.STOPPED
        assert motor.position is None  # awaiting confirmation
        observe(motor, "STOP")  # confirmed
        assert motor.motion is Motion.STOPPED
        assert motor.position is None  # stopped mid-travel: unknown

    def test_stop_when_idle_is_noop(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.STOP)
        assert motor.position == "UP"

    def test_post_stop_window_expires_falls_back_to_state(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        motor.onCommandIssued(Command.STOP)
        assert motor.position is None
        clock.advance(TRAVEL + 1)
        # No confirmation ever arrived; fall back to the stale cloud state.
        assert motor.position == "UP"

    def test_command_reversal(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        assert motor.motion is Motion.CLOSING
        motor.onCommandIssued(Command.UP)
        assert motor.motion is Motion.OPENING

    def test_reopen_during_post_stop_window_starts_motion(self, clock, device):
        # After DOWN then STOP the cloud state may still read UP (stale),
        # but the motor is mid-travel: a new UP command must arm a motion
        # window rather than being treated as idle-at-top.
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.DOWN)
        motor.onCommandIssued(Command.STOP)
        motor.onCommandIssued(Command.UP)
        assert motor.motion is Motion.OPENING

    def test_preset_marks_position_unknown_until_confirmed(self, clock, device):
        motor = make_motor(device, "UP")
        motor.onCommandIssued(Command.PRESET)
        assert motor.motion is Motion.STOPPED
        assert motor.position is None
        observe(motor, "STOP")
        assert motor.position is None

    def test_set_travel_time(self, clock, device):
        motor = make_motor(device, "UP").set_travel_time(10.0)
        motor.onCommandIssued(Command.DOWN)
        clock.advance(11)
        assert motor.motion is Motion.STOPPED


class TestCommandWiring:
    async def test_motor_command_feeds_state_machine(self, clock, device):
        motor = make_motor(device, "UP")
        await motor.down(False)
        device.api.control.assert_called_once_with(Command.DOWN, "channel", "1")
        assert motor.motion is Motion.CLOSING

    async def test_group_command_feeds_each_motor(self, clock, device, mocker):
        motor_a = make_motor(device, "UP")
        motor_b = make_motor(device, "UP")
        device.findMotorsById = mocker.Mock(return_value=[motor_a, motor_b])
        info: GroupInfo = {
            "Name": "Test Group",
            "Favourite": False,
            "Motors": [1, 2],
            "Rooms": [],
            "Icon": "group_icon",
        }
        group = Group(device, "7", info)
        await group.down(False)
        device.api.control.assert_called_once_with(Command.DOWN, "group", "7")
        assert motor_a.motion is Motion.CLOSING
        assert motor_b.motion is Motion.CLOSING
