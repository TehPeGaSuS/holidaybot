"""Exercise offset queries without IRC, timezone downloads or a geocoding service."""
from datetime import timezone
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from holidaybot import Bot, TZParseError, parse_utc_offset


class OffsetTests(TestCase):
    def test_valid_offsets(self):
        for text, minutes in [("UTC+5:45", 345), ("GMT-0330", -210),
                              ("-00:59", -59), ("+14", 840)]:
            with self.subTest(text=text):
                self.assertEqual(parse_utc_offset(text), minutes * 60)

    def test_out_of_range(self):
        for text in ("UTC+5:60", "GMT-0399", "+13:99", "+14:01", "-15"):
            with self.subTest(text=text), self.assertRaises(TZParseError):
                parse_utc_offset(text)


class CommandTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot(irc=AsyncMock(), prefix="!", abbrs={"UTC": 0}, geocoder=Mock(),
                       holiday="Happy New Year", cmd="newyear", month=1, day=1,
                       state=None, zones=[])

    async def test_bad_offsets_do_not_trigger_place_lookups(self):
        for text in ("!time UTC+5:60", "!newyear -0399", "!time +14:01"):
            with self.subTest(text=text):
                self.bot.irc.privmsg.reset_mock()
                await self.bot.on_message("user", "#test", text)
                self.bot.irc.privmsg.assert_awaited_once_with("#test", "timezone offset out of range")
                self.bot.geocoder.tz_for.assert_not_called()

    async def test_place_names_still_work(self):
        self.bot.geocoder.tz_for.return_value = (timezone.utc, "London")
        for cmd in ("!time", "!newyear"):
            with self.subTest(cmd=cmd):
                await self.bot.on_message("user", "#test", cmd + " London")
                self.bot.geocoder.tz_for.assert_called_once_with("london")
                self.bot.geocoder.tz_for.reset_mock()
                self.assertIn("London", self.bot.irc.privmsg.await_args.args[1])
