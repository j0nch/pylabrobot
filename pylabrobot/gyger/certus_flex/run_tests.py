"""Boundary pauses, abort races, and controller issue decoding."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from ._inco_udp import IncoUDP
from .device import CertusFlex, CertusFlexError
from .geometry_tests import registration
from .plans import DispenseStep
from .run import RunAborted, RunControl


class RunTests(unittest.IsolatedAsyncioTestCase):
  """Ensure controls never replay a dose or fire after an abort during motion."""

  def setUp(self) -> None:
    self.device = CertusFlex("example.invalid", head="flex8_angled")
    self.device.serial_number = "C196069"
    self.io = MagicMock(spec=IncoUDP)
    self.device._inco = self.io
    check_plan_patch = patch.object(self.device, "_check_plan", new_callable=AsyncMock)
    self.check_plan: AsyncMock = check_plan_patch.start()
    self.addCleanup(check_plan_patch.stop)
    move_registered_patch = patch.object(self.device, "_move_registered", new_callable=AsyncMock)
    self.move_registered: AsyncMock = move_registered_patch.start()
    self.addCleanup(move_registered_patch.stop)
    move_patch = patch.object(self.device, "_move", new_callable=AsyncMock)
    self.move: AsyncMock = move_patch.start()
    self.addCleanup(move_patch.stop)
    sync_valves_patch = patch.object(self.device, "_sync_valves", new_callable=AsyncMock)
    self.sync_valves: AsyncMock = sync_valves_patch.start()
    self.addCleanup(sync_valves_patch.stop)
    self.io.get_number.return_value = 4.0
    reg = registration()
    self.plan = self.device.plan_dispense(
      reg, [DispenseStep(reg.plate.get_item(w), 1, duration=0.001) for w in ("B2", "B3")]
    )

  async def test_pause_finishes_current_group_and_resumes_once(self) -> None:
    control = RunControl()

    async def barrier() -> None:
      if control.progress.completed_groups == 0:
        control.pause()

    self.sync_valves.side_effect = barrier
    task = asyncio.create_task(self.device.execute_plan(self.plan, control=control))
    await asyncio.wait_for(control.wait_paused(), 1)
    self.assertEqual(control.progress.completed_doses, 1)
    self.assertIsNone(control.progress.uncertain_group)
    self.assertEqual(self.move.await_count, 1)
    control.resume()
    self.assertEqual(await asyncio.wait_for(task, 1), 2)
    self.assertEqual(control.progress.state, "completed")
    self.assertEqual(sum(c.args[0].endswith(".Dispens") for c in self.io.call.call_args_list), 2)
    with self.assertRaises(ValueError):
      control.resume()
    with self.assertRaises(ValueError):
      await self.device.execute_plan(self.plan, control=control)

  async def test_adjacent_wells_share_height_and_finish_at_clearance(self) -> None:
    reg = self.plan.registration
    current = (-62.0, 30.0, reg.clearance)

    async def move(command, x, y, z, profile):
      nonlocal current
      self.assertEqual((command, profile), ("MoveXYZ", "Medium"))
      reg.bounds.check((x, y, z))
      current = (x, y, z)

    self.move.side_effect = move

    async def registered(*args):
      await CertusFlex._move_registered(self.device, *args)

    self.move_registered.side_effect = registered
    with patch.object(self.device, "get_position", new_callable=AsyncMock) as position:
      position.side_effect = lambda: current
      count = await self.device.execute_plan(self.plan, speed="medium", traverse_at_height=True)
    self.assertEqual(count, 2)
    first, second = (g[0].position for g in self.plan.groups)
    self.assertEqual(
      [c.args[1:4] for c in self.move.await_args_list],
      [
        (-62.0, 30.0, reg.clearance),
        (*first[:2], reg.clearance),
        first,
        second,
        (*second[:2], reg.clearance),
      ],
    )
    self.assertEqual(self.sync_valves.await_count, 2)

  async def test_level_travel_raises_for_gaps_diagonals_and_valve_changes(self) -> None:
    reg = self.plan.registration
    for well, channel in (("B4", 1), ("C3", 1), ("C3", 2)):
      with self.subTest(well=well, channel=channel):
        self.move_registered.reset_mock()
        self.move.reset_mock()
        plan = self.device.plan_dispense(
          reg,
          [
            self.plan.groups[0][0].step,
            DispenseStep(reg.plate.get_item(well), channel, duration=0.001),
          ],
        )
        await self.device.execute_plan(plan, traverse_at_height=True)
        self.assertEqual(self.move_registered.await_count, 2)
        self.assertEqual([c.args[3] for c in self.move.await_args_list], [reg.clearance] * 2)

  async def test_level_travel_raises_for_pause(self) -> None:
    run = RunControl()

    async def pause_once():
      if run.progress.completed_groups == 0:
        run.pause()

    self.sync_valves.side_effect = pause_once
    task = asyncio.create_task(
      self.device.execute_plan(self.plan, control=run, traverse_at_height=True)
    )
    await asyncio.wait_for(run.wait_paused(), 1)
    self.assertEqual(self.move.await_args.args[3], self.plan.registration.clearance)
    run.resume()
    self.assertEqual(await asyncio.wait_for(task, 1), 2)
    self.assertEqual(self.move_registered.await_count, 2)

  async def test_level_travel_checks_position_before_next_dose(self) -> None:
    with patch.object(self.device, "get_position", new_callable=AsyncMock, return_value=(0, 0, 0)):
      with self.assertRaisesRegex(CertusFlexError, "does not match target"):
        await self.device.execute_plan(self.plan, traverse_at_height=True)
    self.assertEqual(self.sync_valves.await_count, 1)

  async def test_abort_during_motion_prevents_dose_and_further_motion(self) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def moving(*args) -> None:
      entered.set()
      await release.wait()

    self.move_registered.side_effect = moving
    control = RunControl()
    task = asyncio.create_task(self.device.execute_plan(self.plan, control=control))
    await asyncio.wait_for(entered.wait(), 1)
    await self.device.abort()
    release.set()
    with self.assertRaises(RunAborted):
      await asyncio.wait_for(task, 1)
    self.assertEqual(control.progress.state, "aborted")
    self.assertIsNone(control.progress.uncertain_group)
    self.assertFalse(any(c.args[0].endswith(".Dispens") for c in self.io.call.call_args_list))
    self.assertEqual(sum(c.args[0].endswith(".CloseValve") for c in self.io.call.call_args_list), 8)
    self.move.assert_not_awaited()

  async def test_abort_during_dose_preserves_uncertain_group(self) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def command(path: str, *args) -> None:
      if path.endswith(".Dispens"):
        entered.set()
        await release.wait()

    self.io.call.side_effect = command
    control = RunControl()
    task = asyncio.create_task(self.device.execute_plan(self.plan, control=control))
    await asyncio.wait_for(entered.wait(), 1)
    await self.device.abort()
    release.set()
    with self.assertRaises(RunAborted):
      await asyncio.wait_for(task, 1)
    self.assertEqual(control.progress.uncertain_group, 0)
    self.assertEqual(control.progress.completed_doses, 0)
    self.assertEqual(sum(c.args[0].endswith(".Dispens") for c in self.io.call.call_args_list), 1)

  async def test_abort_wakes_paused_run(self) -> None:
    control = RunControl()
    control.pause()
    task = asyncio.create_task(self.device.execute_plan(self.plan, control=control))
    await asyncio.wait_for(control.wait_paused(), 1)
    await self.device.abort()
    with self.assertRaises(RunAborted):
      await asyncio.wait_for(task, 1)
    self.move_registered.assert_not_awaited()

  async def test_close_failure_is_not_reported_as_success(self) -> None:
    self.io.call.side_effect = TimeoutError("disconnected")
    with self.assertRaisesRegex(CertusFlexError, "Could not confirm"):
      await self.device.close_all()
    self.assertEqual(self.io.call.await_count, 16)

  async def test_fault_details(self) -> None:
    self.io.get_number.side_effect = [1, 42, 1234, 5, 45000]
    self.io.get_string.side_effect = ["Issue0", "PressureRegulator", "Pressure not reached"]
    (fault,) = await self.device.get_faults()
    self.assertEqual((fault.identifier, fault.code, fault.flags), (42, 1234, 5))
    self.assertEqual(fault.text, "Pressure not reached")
    self.assertEqual(fault.task, "PressureRegulator")
    self.io.call.assert_not_awaited()
