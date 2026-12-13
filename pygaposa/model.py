from abc import ABC, abstractmethod
from enum import Enum
from time import monotonic as monotonic_time
from typing import Optional, TypeVar

from pygaposa.api_types import Channel, Command

# Default number of seconds a motor is assumed to keep moving after an
# UP/DOWN command. The cloud API reports only the last command processed,
# never live motion, so motion is inferred for a bounded window.
DEFAULT_TRAVEL_TIME = 60.0


class Motion(str, Enum):
    """Inferred motion of a motor.

    The Gaposa cloud reports the last command a motor processed ("UP",
    "DOWN", "STOP"), not whether it is currently moving. ``Motion`` is
    derived from the commands issued through this library, the state
    transitions observed from the cloud, and a per-motor travel-time
    window.
    """

    OPENING = "OPENING"
    CLOSING = "CLOSING"
    STOPPED = "STOPPED"


class Named:
    """Represents an object with a name and ID."""

    def __init__(self, id: str, name: str):
        self.id: str = id
        self.name: str = name


NamedType = TypeVar("NamedType", bound=Named)


class Updatable(ABC, Named):
    """Represents an object that can be updated from the API."""

    @abstractmethod
    def update(self, update):
        pass


class Controllable(Updatable):
    """Represents an object that can be controlled by the API."""

    @abstractmethod
    async def up(self, waitForUpdate=True):
        pass

    @abstractmethod
    async def down(self, waitForUpdate=True):
        pass

    @abstractmethod
    async def stop(self, waitForUpdate=True):
        pass

    @abstractmethod
    async def preset(self, waitForUpdate=True):
        pass


class Motor(Controllable):
    """Represents a motor in the Gaposa API.

    Beyond the raw cloud state, a motor tracks an inferred motion state
    machine (see :class:`Motion`). The machine is fed by two events:

    - :meth:`onCommandIssued`, called when a command is sent through this
      library (directly or via a group), and
    - observed state transitions from the cloud, applied by :meth:`update`.

    The derived state is exposed through :attr:`motion` and
    :attr:`position`.
    """

    # Class-level defaults so the machine is well-defined before the first
    # update() call (update runs inside MotorImpl.__init__).
    travel_time: float = DEFAULT_TRAVEL_TIME
    _motion: Motion = Motion.STOPPED
    _last_observed: Optional[str] = None
    _pending_command: Optional[Command] = None
    _motion_deadline: Optional[float] = None
    _post_stop_deadline: Optional[float] = None

    def update(self, info: Channel) -> "Motor":
        self.name = info["Name"]
        self.status = info["StatusCode"]
        self.state = info["State"]
        self.running = info["HomeRunning"]
        self.percent = info["HomePercent"]
        self.paused = info["HomePaused"]
        self.location = info["Location"]
        self.icon = info["Icon"]
        self._onObservedState(info["State"])
        return self

    def set_travel_time(self, seconds: float) -> "Motor":
        """Set the assumed full-travel time for this motor, in seconds.

        Bounds the window during which an UP/DOWN command keeps
        :attr:`motion` reporting OPENING/CLOSING, and the window during
        which a STOP command keeps :attr:`position` unknown while the
        cloud state converges.
        """
        self.travel_time = seconds
        return self

    @property
    def motion(self) -> Motion:
        """The inferred motion of the motor right now."""
        self._expireDeadlines()
        return self._motion

    @property
    def position(self) -> Optional[str]:
        """The resting position of the motor: "UP", "DOWN" or None.

        None while the motor is (inferred to be) moving, while a stop is
        awaiting confirmation from the cloud, or when the last processed
        command was a mid-travel STOP (the actual position is unknown).
        """
        self._expireDeadlines()
        if self._motion is not Motion.STOPPED:
            return None
        if self._post_stop_deadline is not None:
            return None
        if self.state in ("UP", "DOWN"):
            return self.state
        return None

    def onCommandIssued(self, command: Command) -> None:
        """Feed a successfully sent command into the motion state machine."""
        self._expireDeadlines()
        if command in (Command.UP, Command.DOWN):
            target = expectedState(command)
            if self._isIdleAt(target):
                # Already resting at the commanded endpoint: no motion.
                return
            self._motion = Motion.OPENING if command is Command.UP else Motion.CLOSING
            self._motion_deadline = self._now() + self.travel_time
            self._pending_command = command
            self._post_stop_deadline = None
        else:  # STOP / PRESET
            if (
                command is Command.STOP
                and self._motion is Motion.STOPPED
                and self._post_stop_deadline is None
            ):
                # Stop on an idle motor is a no-op; don't mark the
                # position unknown just to observe one.
                return
            self._motion = Motion.STOPPED
            self._motion_deadline = None
            self._pending_command = command
            # Position is unknown until the cloud confirms the stop (or,
            # for PRESET, until the move to the preset position is done).
            self._post_stop_deadline = self._now() + self.travel_time

    def _onObservedState(self, observed: str) -> None:
        """Reconcile a cloud-reported state with the motion state machine.

        Only *transitions* are acted on: a reading equal to the previous
        one carries no information (it is stale pre-command state when a
        command is in flight). A transition explained by our own pending
        command merely confirms it. Any other transition is a command
        issued outside this library (e.g. from the RollApp app) and is
        adopted: an observed STOP cancels an inferred motion window
        immediately, and an observed UP/DOWN starts one.
        """
        previous = self._last_observed
        self._last_observed = observed
        if previous is None or observed == previous:
            return
        self._expireDeadlines()

        pending = self._pending_command
        if pending is not None and observed == expectedState(pending):
            # Our own command confirmed by the cloud.
            if pending in (Command.STOP, Command.PRESET):
                self._post_stop_deadline = None
            self._pending_command = None
            return

        # Transition not explained by a pending command: external command.
        self._pending_command = None
        self._post_stop_deadline = None
        if observed == "UP":
            self._motion = Motion.OPENING
            self._motion_deadline = self._now() + self.travel_time
        elif observed == "DOWN":
            self._motion = Motion.CLOSING
            self._motion_deadline = self._now() + self.travel_time
        else:  # "STOP"
            self._motion = Motion.STOPPED
            self._motion_deadline = None

    def _isIdleAt(self, endpoint: str) -> bool:
        """Return True if the motor rests at ``endpoint`` with nothing in flight."""
        return (
            self.state == endpoint
            and self._motion is Motion.STOPPED
            and self._post_stop_deadline is None
        )

    def _expireDeadlines(self) -> None:
        now = self._now()
        if self._motion_deadline is not None and now >= self._motion_deadline:
            # Travel time elapsed: assume the motor reached its endpoint.
            self._motion = Motion.STOPPED
            self._motion_deadline = None
            self._pending_command = None
        if self._post_stop_deadline is not None and now >= self._post_stop_deadline:
            # The cloud never confirmed the stop; fall back to its state.
            self._post_stop_deadline = None
            if self._pending_command in (Command.STOP, Command.PRESET):
                self._pending_command = None

    @staticmethod
    def _now() -> float:
        return monotonic_time()


def expectedState(command: Command) -> str:
    """Return the expected state of a motor after a command is issued."""
    return {
        Command.UP: "UP",
        Command.DOWN: "DOWN",
        Command.STOP: "STOP",
        Command.PRESET: "STOP",
    }[command]
