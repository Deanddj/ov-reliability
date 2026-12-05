# ov-reliability

Can I trust this tram right now? An API that compares the timetable of Dutch trams, buses and
metros with what actually happened, trip by trip, from the real-time data operators publish
through [NDOV Loket](https://ndovloket.nl).

Live at **https://ov.deanj.dev** (click [here](https://ov.deanj.dev/docs) for the docs) for HTM in The Hague, GVB in Amsterdam, RET in Rotterdam,
U-OV in Utrecht, and Connexxion and Transdev buses in several regions. More operators follow.

## Example

    curl 'https://ov.deanj.dev/v1/lines/htm/tram/3/summary?from=2026-10-08T19:00:00Z&to=2026-10-08T20:00:00Z'

```json
{
  "direction": "outbound",
  "trips": {"total": 8, "ran": 8, "cancelled": 0, "missing": 0, "unknown": 0, "not_yet_due": 0, "unplanned": 0},
  "departures": {"total": 164, "known_delay": 76, "unknown_delay": 88, "cancelled": 45},
  "delay_seconds": {"p10": 130, "p50": 882, "p90": 4481}
}
```

That was a bad evening: every tram came, but 45 stops were skipped and the slowest tenth of
departures left more than 74 minutes late.

`/trips` gives the same hour trip by trip, every stop with its planned and actual time:

```json
{
  "journey_number": 30199,
  "direction": "inbound",
  "planned_start": "2026-10-08T20:42:26+02:00",
  "status": "ran",
  "departures": [
    {"stop_name": "Van Speijkstraat", "planned": "2026-10-08T21:30:29+02:00",
     "actual": "2026-10-08T21:34:19+02:00", "delay_seconds": 228, "cancelled": false}
  ]
}
```

A trip that isn't in the timetable has `planned: false`. Some Connexxion buses run as an extra
vehicle on a planned journey; such a trip has the journey's number and a `reinforcement` above 0.

## Endpoints

| Endpoint | Returns |
|---|---|
| `GET /v1/operators` | The operators served, with their company name and region |
| `GET /v1/lines` | The lines served |
| `GET /v1/lines/{operator}/{mode}/{code}/trips` | Every trip in a time range, with its status and departures |
| `GET /v1/lines/{operator}/{mode}/{code}/summary` | Counts and delay percentiles per direction |
| `GET /v1/lines/{operator}/{mode}/{code}/history` | Counts and delays over weeks of finished days, also from one stop to another |
| `GET /v1/stops` | Every stop with the lines that call there |
| `GET /v1/busiest` | The ten lines with the most trips in the last 28 finished days, over all operators, with their delays |

`from` and `to` take ISO 8601 times with an offset (`Z`, or `+02:00` sent as `%2B02:00`); the
default is the last two hours, the maximum seven days. `direction` is `inbound` or `outbound`.
The full schema is at [/docs](https://ov.deanj.dev/docs).

A public number shared by lines in different towns of one region is one line per town:
`cxx-anf/bus/1-arnhem`; `public_code` and `town` tell them apart.

| Status | Meaning |
|---|---|
| `ran` | The tram reported at a stop; an arrival at the last stop alone doesn't count, because GVB closes forgotten trips that way |
| `cancelled` | The operator cancelled it and it never showed up |
| `missing` | It should have started 15 minutes ago and nothing was heard |
| `unknown` | As missing, but the recording had a gap, the feed showed no trips at all, the line has no real-time data (`meta.line.realtime`), or only some of its trips report (limitation `partly_reported`), so it can't be told |
| `not_yet_due` | Not 15 minutes past its planned start yet |

A `missing` trip was not seen, which doesn't prove it didn't run: a vehicle whose reporting is
broken looks the same.

Delays are the ones the operator reported, in seconds. Percentiles use the nearest rank, so each
one is a delay that actually happened. A departure without a reported delay counts under
`unknown_delay`; HTM rarely reports the arrival at a trip's last stop, so that stop usually has
none. A departure is `cancelled` when its stop was skipped or its whole trip was cancelled.

### History

    curl 'https://ov.deanj.dev/v1/lines/htm/tram/3/history?weekdays=mon,tue,wed,thu,fri&between=07:00-09:30&from_stop=Seghwaert&limits=-60,60,180,300'

```json
{
  "direction": "inbound",
  "trips": {"total": 300, "ran": 300, "cancelled": 0, "missing": 0, "unknown": 0},
  "departures": {"total": 300, "known": 296, "unknown": 0, "skipped": 4,
                 "p10": -22, "p50": 26, "p90": 101, "counts": [0, 215, 70, 9, 2]},
  "arrivals": null,
  "days": [
    {"day": "2026-11-09",
     "trips": {"total": 15, "ran": 15, "cancelled": 0, "missing": 0, "unknown": 0},
     "departures": {"total": 15, "known": 15, "unknown": 0, "skipped": 0,
                    "p10": -15, "p50": 46, "p90": 125, "counts": [0, 9, 6, 0, 0]},
     "arrivals": null}
  ]
}
```

On four weeks of weekday mornings every tram came. 215 of the 296 departures with a known delay
were within a minute of the plan and 2 more than five minutes late. `days` splits the same
counts per operating day; one of its entries is shown. `meta.line.limitations`, on every line endpoint, names why a line's data
is known to be weak (`event_service`, `unreliable_vehicles`, `partly_reported`); it is empty for most lines.

| Parameter | Meaning |
|---|---|
| `from_day`, `to_day` | Operating days, inclusive; default the 28 latest finished days, at most 90 |
| `direction` | `inbound` or `outbound` |
| `weekdays` | Like `mon,tue`; the 00:30 tram on Saturday morning is Friday's |
| `between` | Local time of the planned departure at `from_stop`, else of the trip's start; the end is not included; may run past midnight |
| `from_stop`, `to_stop` | Names as in `/v1/stops`, whatever their case and punctuation; only trips that call at both, in that order |
| `limits` | Ascending delays in seconds, at most 10; `counts` holds one number per band between them. Left out: `-60,60,180,300`, the default in `config.toml`; `meta.limits` says which were used |

A value equal to a limit belongs to the band nearer to zero. A day without stored results (it
failed, isn't finished or lies outside the window) is listed in `meta.days_not_computed` and is in
none of the counts. `unplanned` is `null` with a direction, time or stop filter, because unplanned
trips have none of these. `arrivals` counts the arrival at
`to_stop`; where none was reported the departure there stands in (`from_departure` says how often),
because a vehicle that drives past a stop reports no arrival. The last stop has no departure, so it
stays unknown. Platforms of one stop in a row are one stop: arrivals are at the first, departures
from the last. A stop the vehicle comes back to is listed again, and a trip to `to_stop` boards at
the last visit before it.

## How it works

Two recorders store every real-time message (KV6, KV17, SIRI) in hourly files, an archiver keeps
every published NeTEx timetable, a loader puts stop events and cancellations into PostgreSQL, and
the API joins them with the timetable on each request. A further service computes every finished
day once and stores its trips in compact form. The raw data is kept, so a better parser
can always be run over the past. More in [docs/operations.md](docs/operations.md).

Python 3.13, FastAPI, PostgreSQL and Docker Compose on a single VPS. Tested with pytest and
Hypothesis, checked with Ruff and mypy `--strict` on every pull request.

## Running it

    echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
    docker compose up -d --build

The API listens on `127.0.0.1:8470` (`API_PORT` in `.env` changes it). Lines, operators and
thresholds are set in `config.toml`.

The `monitor` service checks the recorders, feeds, day results, timetables, disk and website every
5 minutes and reports to [healthchecks.io](https://healthchecks.io), which sends an email when a
check fails or stops reporting. It needs `HEALTHCHECKS_PING_KEY` in `.env`; the checks are listed in
[docs/operations.md](docs/operations.md).

## Development

    uv sync
    uv run pytest
    uv run ruff check . && uv run ruff format --check .
    uv run mypy

Database tests need PostgreSQL and are skipped without it:

    docker run --rm -d -p 127.0.0.1:5433:5432 -e POSTGRES_PASSWORD=test postgres:18
    OV_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5433/postgres uv run pytest

## Data

Real-time data and timetables from NDOV Loket, CC0. Code under the MIT license.

## Design

The design choices follow *The Pragmatic Programmer* (Hunt and Thomas). A few examples:

- **Tracer bullets**: one line, HTM tram 3, went live end to end before anything was widened.
  GVB trams and buses and all of RET were later added by editing the config alone.
- **Crash early**: a message that makes no sense is rejected and logged, never filled in with
  a default. A recording gap gives `unknown`, not `missing`, and a line without real-time data
  is never reported as on time.
- **Reversibility**: every raw message is kept, so a parser fix can be replayed over the past.
- **Test what must always hold**: the statistics are checked with property-based tests, not
  only with hand-picked examples.
