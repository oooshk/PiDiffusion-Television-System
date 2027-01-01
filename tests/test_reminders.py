"""Programme reminders: set from the guide with a confirming second OK,
announced a minute ahead, and offered as Switch/Cancel at the start."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import reminders
import remote_actions
from direct_playout import DirectPlayout


class _Store(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        p = mock.patch.object(reminders, "_PATH", d / "reminders.json")
        p.start()
        self.addCleanup(p.stop)


class StoreTests(_Store):
    def test_add_find_remove(self):
        start = (datetime.now() + timedelta(hours=1)).replace(microsecond=0).isoformat()
        self.assertEqual(reminders.add(4, start, None, "Show")["status"], "set")
        self.assertIsNotNone(reminders.find(4, start))
        self.assertIsNone(reminders.find(3, start))
        self.assertEqual(reminders.remove(4, start)["status"], "cancelled")
        self.assertEqual(reminders.all_reminders(), [])

    def test_refuses_what_has_started(self):
        past = (datetime.now() - timedelta(minutes=1)).isoformat()
        self.assertIn("error", reminders.add(4, past, None, "Show"))

    def test_stale_ones_are_pruned(self):
        start = (datetime.now() + timedelta(minutes=5)).isoformat()
        reminders.add(4, start, None, "Show")
        later = datetime.now() + timedelta(minutes=30)
        self.assertEqual(reminders.all_reminders(later), [])


def _player():
    p = DirectPlayout.__new__(DirectPlayout)
    p._channel_number = 3
    p._hold_files = None
    p._epg_confirm = None
    p.is_offair = lambda: False
    p.show_epg = mock.Mock(return_value={})
    p._show_reminder = mock.Mock()
    return p


class ConfirmTests(_Store):
    def setUp(self):
        super().setUp()
        self.start = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
        self.f = {"channel": 4, "start": self.start.isoformat(),
                  "end": (self.start + timedelta(hours=1)).isoformat(),
                  "title": "Paranormal Witness", "ended": False, "airing": False,
                  "reminder": False}

    def test_first_ok_asks_second_sets(self):
        p = _player()
        with mock.patch("threading.Timer"):
            r = p._epg_remind_press(self.f)
        self.assertEqual(r["status"], "confirm")
        self.assertIsNone(reminders.find(4, self.f["start"]))
        r = p._epg_remind_press(self.f)
        self.assertEqual(r["status"], "set")
        self.assertIsNotNone(reminders.find(4, self.f["start"]))

    def test_ok_on_another_programme_asks_again(self):
        p = _player()
        with mock.patch("threading.Timer"):
            p._epg_remind_press(self.f)
            other = {**self.f, "start": (self.start + timedelta(hours=1)).isoformat()}
            self.assertEqual(p._epg_remind_press(other)["status"], "confirm")
        self.assertEqual(reminders.all_reminders(), [])

    def test_set_one_is_cancelled_the_same_way(self):
        reminders.add(4, self.f["start"], None, "Paranormal Witness")
        p = _player()
        f = {**self.f, "reminder": True}
        with mock.patch("threading.Timer"):
            self.assertEqual(p._epg_remind_press(f)["mode"], "cancel")
        self.assertEqual(p._epg_remind_press(f)["status"], "cancelled")


class TickTests(_Store):
    def test_warns_a_minute_ahead_then_prompts_at_the_start(self):
        p = _player()
        start = (datetime.now() + timedelta(seconds=45)).replace(microsecond=0)
        reminders.add(4, start.isoformat(), None, "Show")
        p._reminder_tick(start - timedelta(seconds=45))
        p._reminder_tick(start - timedelta(seconds=40))       # not twice
        self.assertEqual([c.args[0] for c in p._show_reminder.call_args_list], ["soon"])
        p._reminder_tick(start + timedelta(seconds=2))
        self.assertEqual([c.args[0] for c in p._show_reminder.call_args_list], ["soon", "start"])
        self.assertEqual(reminders.all_reminders(start), [])

    def test_off_air_shows_nothing(self):
        p = _player()
        p.is_offair = lambda: True
        start = (datetime.now() + timedelta(seconds=30)).replace(microsecond=0)
        reminders.add(4, start.isoformat(), None, "Show")
        p._reminder_tick(start - timedelta(seconds=30))
        p._reminder_tick(start + timedelta(seconds=1))
        p._show_reminder.assert_not_called()


class AnswerTests(unittest.TestCase):
    def test_switch_tunes_to_the_reminded_channel(self):
        p = _player()
        p._reminder_prompt = {"channel": 4, "title": "Show", "buttons": True, "gen": 1}
        p.mpv = mock.Mock()
        p.switch_channel = mock.Mock(return_value={"status": "switched"})
        self.assertEqual(p.reminder_answer(True)["status"], "switched")
        p.switch_channel.assert_called_once_with(4)
        self.assertFalse(p.reminder_prompt_on())

    def test_cancel_just_closes_it(self):
        p = _player()
        p._reminder_prompt = {"channel": 4, "title": "Show", "buttons": True, "gen": 1}
        p.mpv = mock.Mock()
        p.switch_channel = mock.Mock()
        self.assertEqual(p.reminder_answer(False)["status"], "cancelled")
        p.switch_channel.assert_not_called()


class KeyRoutingTests(unittest.TestCase):
    def _fired(self, action, mode):
        with mock.patch.object(remote_actions, "_mode", return_value=mode), \
                mock.patch.object(remote_actions, "_call") as call:
            remote_actions.fire(action)
        return call.call_args.args[1], call.call_args.args[2]

    def test_ok_and_back_answer_the_pop_up_even_over_the_guide(self):
        both = {"reminder": True, "epg": True}
        self.assertEqual(self._fired("select", both), ("/api/control/reminder", {"switch": True}))
        self.assertEqual(self._fired("epg_left", both), ("/api/control/reminder", {"cancel": True}))

    def test_without_the_pop_up_ok_is_the_guide_again(self):
        self.assertEqual(self._fired("select", {"epg": True}),
                         ("/api/control/epg", {"select": True}))


if __name__ == "__main__":
    unittest.main()
