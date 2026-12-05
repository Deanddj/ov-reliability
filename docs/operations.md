# Operations

How the services behave and how to check them on the server.

## Recorders

    docker compose logs --since 2h collector
    docker compose logs --since 2h collector-siri

Every hour the recorder logs one line about the hour that just ended, such as

    2026-10-07 15:00:02,114 INFO ov_reliability.collector.recorder 2026-10-07T14Z: 51249 records (/GVB/KV17cvlinfo=12, /GVB/KV6posinfo=20311, /IVU/KV6posinfo=1020, /RIG/KV17cvlinfo=35, /RIG/KV6posinfo=29870, _recorder=1), 0 bad payloads, 210.4 MB written, 61.2 GB free

The count includes the markers described below, listed under `_recorder`. The size is the
uncompressed size of the records.

A WARNING means something needs attention: a watched topic that has gone quiet during service
hours, a subscribed topic that sent nothing in the first hour, a payload that couldn't be
decoded, or low disk space. In the last case the hourly line itself is logged as a WARNING
and ends with `; low free disk, warning below 10 GB`.

## Timetables

The `timetables` service checks the NeTEx directories on
[data.ndovloket.nl](https://data.ndovloket.nl/netex/) every hour, for the operators listed in
`config.toml`, and downloads every file it hasn't stored yet. A replaced timetable disappears
from the source, and a new one only covers the days from its publication on, so the timetable
for a past day can only be found here.

Files are kept unchanged in the `timetables` volume as `<operator>/<original name>`. A file is
only stored after it has been decompressed in full and starts as XML. Nothing is overwritten:
if a file is republished under the same name with different content, the new version is
stored beside it as `<name>.<first 8 characters of its sha256>.xml.gz`.

`index.jsonl` has one line per stored file:

    {"stored_at":"2026-10-08T12:12:20.512Z","operator":"ret","name":"NeTEx_RET_ALL_20261005_20261005_version415_v930.xml.gz","file":"ret/NeTEx_RET_ALL_20261005_20261005_version415_v930.xml.gz","bytes":3191007,"sha256":"...","listed_modified":"05-Oct-2026 14:11"}

`listed_modified` is the modification time as the listing shows it (local time, no zone).

After each check the service logs one line:

    docker compose logs --since 2h timetables

    2026-10-08 12:12:35,790 INFO ov_reliability.timetables.archiver check done: 8 operators, 38 listed, 38 new (70.9 MB), 0 republished, 0 errors, 794.9 GB free

A listing that can't be fetched or a download that fails is a WARNING and is tried again at
the next check. A listing page that no longer looks like the one this parser knows is an ERROR,
and so is a check in which every operator failed.

At startup the service compares the index with the files. A file that was stored but never
indexed (a crash between the two steps) is added to the index with `listed_modified` set to
`null`, and a cut-off last index line is removed; both are logged as a WARNING. An index line
whose file is missing or has a different size stops the service, because something outside it
changed the archive.

### Planned trips

To see which trips the archived timetables plan for a line on a day:

    docker compose exec timetables /app/.venv/bin/python -m ov_reliability.timetables.plan htm tram 3 2026-10-08

    htm tram 3, 2026-10-08, files: NeTEx_HTM_Bus_20260924_20261005_new.xml.gz, NeTEx_HTM_Rail_20260923_20261005_new.xml.gz
    04:51  journey 30004   pn 3    outbound  Zoetermeer  Centrum      04:51 -> 05:00  4 stops
    05:00  journey 30001   pn 3    inbound   Den Haag  Loosduinen     05:00 -> 06:06  41 stops
    ...
    outbound 109 trips, inbound 105 trips

The arguments are the operator's archive directory, the NeTEx transport mode, the public line
code and the operating day. Times are local. `--journey 30001` prints every stop of that trip
with its planned arrival and departure.

For each series of an operator (the third part of the file name) the newest file valid on the
day is used. A day no file covers, or a file that doesn't make sense (a reference to something
that isn't there, a missing run time), exits with code 1 and says why.

## The archive

Messages are stored as one gzipped JSON Lines file per hour in the `archive` volume, named by
UTC hour and a sequence number: `2026-10-07T14Z.0.jsonl.gz`. After a restart within the same
hour the recorder starts a new file with the next number. Each line is one record:

    {"received_at":"2026-10-07T14:03:12.481Z","topic":"/RIG/KV6posinfo","payload":"<?xml ..."}

A payload that can't be decoded is kept as `payload_b64` (the raw bytes, base64) with an
`error` field instead of `payload`.

Lines with `"topic":"_recorder"` are markers (`started`, `stopped`, `connected`,
`disconnected`, `silence_start`, `silence_end`). They make every gap explainable: later,
"no data" can be told apart from "no traffic".

To look at the latest file:

    docker compose exec -T collector sh -c 'zcat /data/archive/$(ls -t /data/archive | head -1)' | head

The file being written is cut off at the last flush, so zcat may report an unexpected end of
file; the lines before it are fine.

The metro recorder writes the same files and markers to its own `archive-siri` volume.

## Database

The `loader` service reads the files of both archives (`[[loader.archives]]`) in order and
writes to the `postgres` service. It remembers per archive how far it got (file and record) in
the same transaction as the rows, so a restart never loads a message twice or skips one. On its
first start it begins with the oldest file in each archive.

What it stores, for the data owners in `[loader] data_owners`:

- `stop_events`: KV6 `ARRIVAL` and `DEPARTURE`, with the delay exactly as the operator reported
  it. These are what a departure's delay is read from. For the metro, each SIRI `RecordedCall`
  gives an `ARRIVAL` and a `DEPARTURE`, with the actual minus the aimed time as the delay.
- `trips_seen`: one row per trip that sent an `ARRIVAL`, `ONSTOP` or `DEPARTURE`. `ONSTOP` repeats
  every minute while a vehicle stands still, so it only counts here, not as rows of its own.
- `journey_mutations`: KV17 `CANCEL`, `RECOVER`, `NOTMONITORED` and `SHORTEN` (a skipped stop).
  A SIRI journey or call with `Cancellation=true` is stored as `CANCEL` or `SHORTEN`, but only
  when it arrived before the trip's last planned stop: GVB marks every journey cancelled again
  at 03:00, after the day has run.
- `recorder_markers`, `load_progress` and `bad_messages`.

Position updates between stops (`ONROUTE`), KV15 messages and SIRI `VehicleMonitoringDelivery`
stay in the raw archive only.

The day tables have one partition per operating day. Days older than `window_days` (90) are
dropped once an hour.

A message that can't be read (broken XML, a missing field, a time that can't be right) is
stored in `bad_messages` with the reason, and loading goes on; the hourly line is then a
WARNING. A damaged archive file that is already complete stops the loader with an ERROR.

Every hour the loader logs one line per archive:

    docker compose logs --since 2h loader

    2026-10-09 09:00:06,012 INFO ov_reliability.loader Last hour from collector: 32765 records, 78492 stop events, 533 mutations, 0 bad messages; data until 2026-10-09T08:59:59.950000+00:00 (6 s behind)

### Replay

When the parser changes, the database is rebuilt from the raw archive:

    docker compose stop loader days
    docker compose run --rm loader /app/.venv/bin/python -m ov_reliability.loader replay
    docker compose start loader

Replay empties the days from the day after the oldest archive file on, and the loader then
reads every file again. Older days stay as they are, because their raw files are gone. With two
archives the later of their oldest files counts; the SIRI archive keeps 30 days, so a replay
rebuilds the last 30 days. Start `days` again once the loader has caught up, so it doesn't compute
a day that is half loaded, and then compute the replayed days again (see below).

A new data owner's history is loaded without stopping anything. Add the owner to
`[loader] data_owners` and restart `loader` first, so its new messages are stored from then on;
then replay only that owner from every archive file:

    docker compose run -d --name replay-ebs loader /app/.venv/bin/python -m ov_reliability.loader replay --owner EBS
    docker logs -f replay-ebs
    docker rm replay-ebs

It runs next to the loader and stores only that owner's stop events, seen trips and mutations,
from the day after the oldest archive file on. Load positions, recorder markers and other owners
stay as they are, and bad messages are only counted in its last log line. Storing a row twice
changes nothing, so the overlap with the loader is harmless and a stopped replay can be started
again. A 60-day archive takes a few hours.

## Day results

The `days` service computes every finished operating day once, with the rules of `/trips`, and
stores one row per planned trip in `day_trips`. A day is finished at `compute_after` the next
morning, once the loader is past that moment. Results leave with the loader's window.

    docker compose logs --since 24h days

    2026-12-03 09:03:12,114 INFO ov_reliability.days htm 2026-12-02: 33 lines, 4211 trips in 41 s

An ERROR `<operator> <day> could not be computed` means that the day is absent from the results;
it is tried again every hour.

A stored day stays as it was computed. After a rule fix or a replay, compute it again. Days that
can't be computed yet are named as an ERROR:

    docker compose run --rm days /app/.venv/bin/python -m ov_reliability.days recompute 2026-11-01 2026-11-30

## Monitoring

The `monitor` service runs these checks every `interval_minutes` and reports each to healthchecks.io.
A failing check logs a WARNING and reports the reason.

| Check | Fails when |
|---|---|
| `data-<recorder>` | the newest loaded message is too old: the recorder, the loader or the database stopped |
| `feed-<name>` | no trip of today's operating day was seen for `feed_minutes`; a frozen feed can stay connected |
| `days` | one of the last finished days isn't computed |
| `timetables` | no check in which every operator succeeded for `timetables_hours`, or a served operator has no lines in `lines_url` (the API leaves out an operator whose timetables it can't read or that has no file for today) |
| `disk` | less than `min_free_gb` is free |
| `website` | a page fails twice in a row, requested from the server itself |

A check that can't be measured reports nothing, so healthchecks.io raises it once its grace time is
over. Only `data-*` reports an unreachable database. At healthchecks.io every check has a period
of 5 minutes and a grace time of 15 minutes (`data-*`, `website`) or 1 hour (the rest).

    docker compose logs --since 2h monitor

## Lines

Which operators and lines are recorded, stored and served is set in `config.toml`; the GVB metro
is recorded with `config.siri.toml`. A service reads its configuration when it starts, so restart
the ones whose sections changed.

| Key | What it does | Read by |
|---|---|---|
| `[source] topics` | the streams the recorder subscribes to | `collector` (`collector-siri`) |
| `[monitoring] watched_topics` | topics the recorder warns about when they go quiet | `collector` (`collector-siri`) |
| `[timetables] operators` | whose NeTEx timetables are archived | `timetables`, `api`, `days`, `monitor` |
| `[loader] data_owners` | whose KV6 and KV17 messages are stored | `loader` |
| `[api] lines` | the lines served, as `operator/mode/code` with `*` for any mode or code | `api`, `days`, `monitor` |
| `[[api.realtime]]` | which recorder and topics carry the real-time data of which lines; `match_by_time` when journey numbers can't be trusted | `api`, `days`, `monitor` |
| `[api] no_realtime` | served lines that report nothing, so their trips are `unknown` | `api`, `days` |
| `[api] partial_realtime` | served lines that report only some of their trips: an unreported trip is `unknown`, not `missing`, and the line gets the limitation `partly_reported` | `api`, `days` |
| `[api.operators]` | every served operator's company `name` and `region`, shown on the website; for an operator that is only some NeTEx series of a timetable operator, also `timetables` and `series` | `api`, `days` |
| `[api] ignore_planning_numbers` | planning numbers in the timetable that are not a service riders see | `api`, `days` |
| `[[api.limitations]]` | lines whose data is known to be weak | `api` |
| `[[monitor.feeds]]` | the lines watched together for a frozen feed | `monitor` |

The services refuse to start on a configuration that doesn't add up: a served line without a
real-time source or a `no_realtime` entry (or with both), overlapping real-time entries, a
served operator without an `[api.operators]` entry, an operator whose timetables aren't archived, a limitation or partly reported line that isn't served, a line both partly reported and in `no_realtime`, or a served
line that isn't in exactly one feed. They also refuse a `one_line` entry or a town for an
operator that isn't served or for an ignored planning number, a planning number with both a town
and a `one_line` entry or under two towns, and a town's planning number written as anything but
the number itself.

### Adding an operator or region

1. Check that the recorder already subscribes to its topics. If not, add them to `[source] topics`
   and `[monitoring] watched_topics` and restart `collector`; nothing from before that is
   recorded.
2. Add it to `[timetables] operators` and `[loader] data_owners` when it isn't there.
3. Add an `[api.operators]` entry with its `name` and `region`. For one region of a company
   whose timetables cover several, the code names both (`cxx-aml`) and the entry gives the
   timetable operator and its NeTEx series: `timetables = "cxx", series = ["AML"]`. Add its lines
   to `[api] lines`, with an `[[api.realtime]]` entry or `no_realtime`, and where needed
   `ignore_planning_numbers`. A scheduled line that publishes no real-time data goes in
   `no_realtime`, so riders find it and read that there is no data. One whose same journeys go
   unreported day after day (buses that never report, or another operator's) goes in
   `partial_realtime`. An on-demand service or a
   planning number that never runs goes in `ignore_planning_numbers`.
4. Add a `[[monitor.feeds]]` entry, and create the check `feed-<name>` at healthchecks.io before
   `monitor` restarts.
5. `docker compose restart timetables loader api days monitor`.
6. A new data owner's earlier messages are only in the raw archive: [replay](#replay) that
   owner. For new lines, [compute the stored days again](#day-results); a day that is already
   computed for the operator doesn't get them by itself.

Before trusting the numbers, check for a few days and lines:

- delays against the raw messages of the same trips;
- trips that are `missing` or unplanned in large numbers, which usually means that the timetable
  and the real-time data don't match, or that planning numbers should be ignored;
- long stretches without any trip while the recorder was connected (a frozen feed).

### Splitting a shared number

Planning numbers of one operator that share a mode and public number must be told apart. When
they are the same line (both directions of a loop, variants of a route), list every one of them as
`"operator/planning number"` in `[api] one_line`. When they are different lines in different
towns, give each its town:

    [api.towns.cxx-anf]
    Arnhem = ["A001"]
    Ede = ["E001"]
    Nijmegen = ["X001"]

Each town is then a line of its own, `cxx-anf/bus/1-arnhem`; the code without a town is no longer
a line. Line patterns (`lines`, `no_realtime`, `partial_realtime`, limitations, real-time entries)
must use the full code. Restart `api` and `days`, and
[compute the stored days again](#day-results) so the history is split too.

A number that is neither is a conflict. The `days` service then logs an ERROR with
`is shared by` and doesn't compute that operator's day, and the API leaves the number out and
answers its URL with 404 and the reason. Look in the timetable where each planning number runs,
add it to its town or to `one_line` (a new planning number of a number already in `one_line` must
be added too), and restart `api` and `days`; `days` then computes the missing days.

When the API can't read an operator's timetable of today, it logs `Cannot read the timetables of`,
leaves that operator out of `/v1/stops` and `/v1/busiest` and answers 503 for its history. It tries
again when a new timetable is archived, the next day or after a restart.

### Removing one

Take it out of `[api] lines`, `[[api.realtime]]` or `no_realtime`, `partial_realtime`, `[[api.limitations]]`,
`[api.operators]`, `ignore_planning_numbers` and `[[monitor.feeds]]`, and delete its check at
healthchecks.io. For a whole operator also take it out of `[loader] data_owners` and
`[timetables] operators` unless another operator reads them. Restart the services as above. Stored
days stay until the window drops them, and are no longer served.

### Known limitations

A line gets one when its numbers were investigated, the cause is known and our code can't fix it.
The API returns the reason in `meta.line.limitations` and the website shows a warning for it.

    [[api.limitations]]
    reason = "event_service"
    lines = ["ret/tram/12"]

| Reason | Meaning |
|---|---|
| `event_service` | runs for events, so the typical delay can mislead, and "not seen" means no data |
| `unreliable_vehicles` | some vehicles report poorly, so trips can show as not seen while they ran |
| `partly_reported` | only some trips send live data; set for every line in `partial_realtime`, not in `[[api.limitations]]` |

Add or change an entry, then `docker compose restart api`. Note in the decision log what was
investigated and why the line got the reason.

A new reason code needs more than configuration: add it to `Reason` in
`src/ov_reliability/config.py`, update `tests/fixtures/openapi.json`, deploy the API, then
regenerate the website's schema (`npm run types`) and word the reason in its texts; the website
doesn't type-check until it has both languages.

When the cause is fixed, remove the entry, restart `api` and note that too.
