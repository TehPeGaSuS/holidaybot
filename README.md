# HolidayBot

An IRC bot that announces Christmas and New Year as they arrive in each
timezone around the world. It also tells you how long is left for any place
you ask about.

It comes as two scripts, `pyxmasbot.py` for Christmas and `pynewyearbot.py`
for New Year, which share their code in `holidaybot.py`. It started as a
Python version of [xmasbot](https://github.com/TehPeGaSuS/xmasbot).

## What they do

Connect to an IRC server, join one or more channels, and announce a holiday
as it arrives in each UTC offset in order, from UTC+14 down to UTC-12. They
also answer commands in-channel:

- `!next` — time until the next announcement
- `!previous` / `!prev` — time since the last one
- `!remaining` — how many timezones are left this cycle
- `!xmas <location|TZ abbr|UTC offset>` (pyxmasbot) / `!newyear ...`
  (pynewyearbot) — holiday status for a place, e.g. `!xmas Tokyo`,
  `!xmas CET`, `!xmas UTC+9`
- `!time <location|TZ abbr|UTC offset>` — current time for a place
- `!time` — current UTC time
- `!help` — list commands
- `!source` — link to this repo

### Place lookups

Two ways to turn `Tokyo` or `paris, texas` into a timezone; pick one with
`--geocoder`:

- **`geonames`**: a local copy of the [GeoNames](https://www.geonames.org/)
  list (every place with more than 500 inhabitants). No API key and no request
  limits. The first start downloads about 14 MB and builds
  `state/geonames.sqlite` in the background, which takes around 30 seconds;
  until then lookups answer "try again in a bit". A restart refreshes it once
  it's 30 days old. When several places share a name, the bigger one usually
  wins; add a region or country to pick another. Country names are in English.
- **`locationiq`** (default): the [LocationIQ](https://locationiq.com/) API,
  which needs a free API key (free tier: 5,000 req/day, 2 req/sec).

Try the GeoNames lookups without starting the bot:

```
~/virtualenv/bin/python3 geonames.py lisbon "paris, texas" "porto portugal"
```

GeoNames data is licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## How it works

- **Timezones**: `tz.json` lists the places to announce, each with its IANA
  timezone name (`{"country": "Canada", "city": "Vancouver", "tz":
  "America/Vancouver"}`). At startup, before connecting, the bot downloads the
  latest [tzdata](https://pypi.org/project/tzdata/) from PyPI into `state/`
  and uses it to group the places by their UTC offset on the holiday, so
  nothing depends on how old the machine's own timezone data is. If the
  download fails, it uses the last one it saved, or else the machine's own
  data. Timezone abbreviations (`UTC`, `CET`, `PST`, ...) come from the same
  data. Restart the bot to pick up a newer release.
- **IRC**: a small hand-rolled `asyncio` client — connect over TLS, register,
  join channels, answer commands, SASL PLAIN, and reconnect after a disconnect
  or when the server stops answering. Messages too long for one IRC line are
  split between countries. IRC bold/color formatting, with only the holiday's
  name and year in color, is on by default (`--no-colors` to disable).
- **Scheduling**: an async loop walks the sorted timezone list, sleeping
  until each one's local midnight on the target date, broadcasting the
  holiday message, then rolling over to next year once all zones are done.
  Everything is computed in UTC, so the machine's own timezone doesn't matter
  (its clock does have to be right).
- **Restarts**: the last announcement sent to each channel is saved in
  `state/<command>-<host>-<id>.json`, next to the scripts, so a restart or
  reconnect doesn't repeat it. Delete the file to have it announced again. A
  greeting missed while offline is still sent if the bot is back within an hour. Channels
  the bot couldn't join are retried every 5 minutes, and get the countdown
  once it's in.
- **One copy at a time**: a second copy with the same server, port, nick and
  login exits straight away, so starting the bot twice does no harm. Copies
  for different networks, or for Christmas and New Year, can run side by side.

## Install

```
python3 -m venv ~/virtualenv
~/virtualenv/bin/pip install -r requirements.txt
```

Debian and Ubuntu don't let `pip` install outside a virtual environment. If
the first command fails there, run `sudo apt install python3-venv` and try
again.

There's no need to activate it: everything below calls its Python directly.

The bot keeps its downloads and saved announcements in a `state/` folder next
to the scripts, created on first start, so it needs write access there.

## Usage

```
~/virtualenv/bin/python3 pyxmasbot.py --geocoder geonames --host irc.libera.chat --nick pyxmasbot --channels '#test'

~/virtualenv/bin/python3 pynewyearbot.py --geocoder geonames --host irc.libera.chat --nick pynewyearbot --channels '#test'
```

Or with LocationIQ:

```
export LOCATIONIQ_API_KEY=your-locationiq-api-key

~/virtualenv/bin/python3 pyxmasbot.py --host irc.libera.chat --nick pyxmasbot --channels '#test'
```

`$LOCATIONIQ_API_KEY` is picked up automatically (`--api-key` overrides it if
both are set), so one API key covers every network without repeating it. A
`.env` file (`LOCATIONIQ_API_KEY=...`, one `KEY=VALUE` per line) in the
working directory or next to the scripts is loaded automatically too, without overriding a variable
that's already set in the real environment.

| Flag | Config field | Default | Description |
|---|---|---|---|
| `--host` | `host` | *(required)* | IRC server hostname |
| `--port` | `port` | `6697`, or `6667` if `no_ssl` | IRC server port |
| `--nick` | `nick` | *(required)* | bot nickname |
| `--channels` | `channels` | *(required)* | one or more channels, e.g. `--channels '#test' '#test2'` |
| `--api-key` | `api_key` | `$LOCATIONIQ_API_KEY` | LocationIQ API key, required unless `geocoder` is `geonames` |
| `--prefix` | `prefix` | `!` | command prefix |
| `--geocoder` | `geocoder` | `locationiq` | place lookups: `locationiq`, or `geonames` (local, no API key) |
| `--geocoder-url` | `geocoder_url` | `https://us1.locationiq.com/v1` | LocationIQ (or Nominatim-compatible) server |
| `--colors` / `--no-colors` | `colors` (bool) | on | use IRC bold/color formatting in messages |
| `--password` | `password` | | IRC server password |
| `--sasl-nick` / `--sasl-pass` | `sasl_nick` / `sasl_pass` | | SASL PLAIN credentials |
| `--no-ssl` | `no_ssl` (bool) | | disable TLS |
| `--bind` | `bind` | | local IPv4/IPv6 address to bind the outgoing connection to |
| `--alt-nick` | `alt_nick` | | nick to try if `--nick` is taken, before `nick_`/`nick__`/`nick___` |
| `--once` | | | only run during the holiday (see below); also works with `--config` |

### Multiple networks

Pass `--config networks.jsonc` instead of the flags above to run several
networks from one process. It's JSON with `//` and `/* */` comments allowed
(stripped before parsing — see `networks.example.jsonc`). Each network takes
the same fields as the CLI flags, with only `host`/`nick`/`channels`
required. Put settings shared across every network — typically `geocoder`
or `api_key` — at the top level alongside `networks`; a network can still override a shared
field for itself:

```jsonc
{
  "geocoder": "geonames",
  "networks": [
    {
      "host": "irc.libera.chat",
      "nick": "pyxmasbot",
      "channels": ["#test"]
    }
  ]
}
```

A plain `[{...}, {...}]` list (no shared settings, so `geocoder` or `api_key` per entry, or the
key via `$LOCATIONIQ_API_KEY`/`.env`) still works too.

### Starting it every year

With `--once`, the bot only runs from 09:00 UTC on the eve, an hour before the
first timezone, until 10 minutes after "That's it" at 12:00 UTC on the day.
"That's it" then also says how long until next year's. Started at any other
time, the bot exits straight away. It always checks in UTC, so the server's
timezone doesn't matter.

That makes it safe to try every 10 minutes, with cron or systemd (use one, not
both). It starts on time, and comes back after a crash or a reboot.

It also keeps a log, `state/<bot>-<config or host>.log`, and deletes it at the
end if every channel got everything. If the file is still there, something
went wrong and it says what.

#### With cron

Add a line per bot to your user's crontab (`crontab -e`):

```
*/10 * * 12 * ~/virtualenv/bin/python3 ~/holidaybot/pyxmasbot.py --once --config ~/holidaybot/networks.jsonc
*/10 * * 12,1 * ~/virtualenv/bin/python3 ~/holidaybot/pynewyearbot.py --once --config ~/holidaybot/networks.jsonc
```

There's no need for exact dates: each bot knows its own holiday, and exits
straight away at any other time.

To stop a bot early, comment out its line first, or it comes back within 10
minutes. Then `pkill -f pyxmasbot.py`.

#### With systemd

The units in `systemd/` are for your own user, no root needed:

```
mkdir -p ~/.config/systemd/user/
cp systemd/* ~/.config/systemd/user/
```

Edit the two `.service` files in `~/.config/systemd/user/` if the bot isn't in
`~/holidaybot`, its virtual environment isn't `~/virtualenv`, or its config
isn't called `networks.jsonc`. Each bot can have a
config of its own, e.g. for a different nick. Then:

```
loginctl enable-linger
systemctl --user daemon-reload
systemctl --user enable --now pyxmasbot.timer pynewyearbot.timer
```

- `enable-linger` lets your units run while you're logged out, and start at
  boot. Some servers only let root do it: `sudo loginctl enable-linger <user>`.
- `enable --now` starts the timers, not the bots. `systemctl --user
  list-timers` shows when they will start.
- The timers fire every 10 minutes during the holiday, so the bot comes back
  after a reboot. To stop it early, stop the timer too: `systemctl --user stop
  pyxmasbot.timer pyxmasbot.service`.
- `journalctl --user -u pyxmasbot` has the same log, and keeps it.

## Credits

Inspired by [ugjka/newyearsbot](https://github.com/ugjka/newyearsbot), the
original New Year's Eve IRC bot written in Go.
