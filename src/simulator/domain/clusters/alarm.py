from enum import IntEnum
from typing import Optional

from src.simulator.domain.clusters.base import Cluster
from src.simulator.domain.result import Result, ErrorCode


class AlarmCode(IntEnum):
    """Generic alarm reasons for an audible device alarm.

    ``NONE`` means no alarm is sounding. The remaining codes are intentionally
    generic so the same cluster can be reused across many appliance types
    (a refrigerator door-open beep, a finished-cycle chime, a malfunction
    warning, ...).
    """

    NONE = 0
    CYCLE_COMPLETE = 1
    MALFUNCTION = 2
    MAINTENANCE = 3


class AlarmCluster(Cluster):
    """A simple, reusable audible-alarm cluster.

    Unlike :class:`DishwasherAlarmCluster` (which models latched Matter alarm
    bitmaps), this cluster represents a single on/off "the device is making an
    alarm sound" state that can be turned on (``Trigger``) and, more
    importantly, turned off (``Silence``).

    Attributes:
        AlarmActive: ``True`` while the alarm is sounding (read-only; managed
            via the ``Trigger``/``Silence`` commands).
        AlarmCode: the reason the alarm is sounding, ``AlarmCode.NONE`` when
            silent (read-only).
    """

    def __init__(self):
        super().__init__(cluster_id="Alarm")

        self.attributes = {
            "AlarmActive": False,
            "AlarmCode": int(AlarmCode.NONE),
        }

        self.commands = {
            "Trigger": self._trigger,
            "Silence": self._silence,
        }

        # AlarmActive / AlarmCode are state managed through the commands above,
        # not directly writable (mirrors how DishwasherAlarm guards State).
        self.readonly_attributes = {"AlarmActive", "AlarmCode"}

    def _trigger(self, AlarmCode: int = int(AlarmCode.MALFUNCTION)) -> Result:
        """Start the alarm sound with the given reason code."""
        if not isinstance(AlarmCode, int) or isinstance(AlarmCode, bool):
            return Result.fail(
                error_code=ErrorCode.INVALID_ARGUMENT,
                error_message="AlarmCode must be an integer",
                error_detail=f"Provided value: {AlarmCode}",
            )

        code = int(AlarmCode)
        self.attributes["AlarmActive"] = True
        self.attributes["AlarmCode"] = code

        return Result.ok(
            {
                "cluster": self.cluster_id,
                "command": "Trigger",
                "AlarmActive": True,
                "AlarmCode": code,
            }
        )

    def _silence(self) -> Result:
        """Stop the alarm sound (the "turn off the alarm" action)."""
        old_code = self.attributes["AlarmCode"]
        self.attributes["AlarmActive"] = False
        self.attributes["AlarmCode"] = int(AlarmCode.NONE)

        return Result.ok(
            {
                "cluster": self.cluster_id,
                "command": "Silence",
                "AlarmActive": False,
                "old_code": old_code,
            }
        )
