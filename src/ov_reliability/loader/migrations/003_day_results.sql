-- Finished operating days as the days service computed them. Read per line, so not partitioned.

CREATE TABLE day_patterns (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    content text NOT NULL UNIQUE,
    direction text,
    destination text,
    -- Per stop: [sequence, stop code, stop name, arrival, departure], in seconds after the start.
    stops jsonb NOT NULL
);

CREATE TABLE day_trips (
    operating_day date NOT NULL,
    operator text NOT NULL,
    mode text NOT NULL,
    code text NOT NULL,
    planning_number text NOT NULL,
    journey_number integer NOT NULL,
    pattern bigint NOT NULL REFERENCES day_patterns,
    start timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('ran', 'cancelled', 'missing', 'unknown')),
    -- Array positions match the pattern's stops.
    departure_delays integer[],
    arrival_delays integer[],
    skipped smallint[],
    PRIMARY KEY (operator, mode, code, operating_day, planning_number, journey_number)
);

CREATE INDEX day_trips_day ON day_trips (operating_day);
CREATE INDEX day_trips_pattern ON day_trips (pattern);

-- A row here means that the line's day is computed, also when it had no trips.
CREATE TABLE day_lines (
    operating_day date NOT NULL,
    operator text NOT NULL,
    mode text NOT NULL,
    code text NOT NULL,
    realtime boolean NOT NULL,
    unplanned integer NOT NULL CHECK (unplanned >= 0),
    gaps jsonb NOT NULL,
    timetable_files text[] NOT NULL,
    computed_at timestamptz NOT NULL,
    PRIMARY KEY (operator, operating_day, mode, code)
);
