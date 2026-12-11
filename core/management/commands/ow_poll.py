"""
Open Wearables polling pipeline.

Cron-driven sidecar command that pulls observations from Open Wearables and
ingests them as JHE Observations.

Modes (selected via the ``ow.ingest_mode`` JheSetting):

* ``normalized`` (default): query the OW route each type is served from
  (see ``OW_TYPE_TO_ROUTE``), convert each sample with ``omh_shim.convert(source="ow_normalized")``
  and persist as Observations. Dedup is enforced by a paired
  ``ObservationIdentifier`` row with ``system="ow:normalized"`` and
  ``value=<the fetcher's dedupe key>``.

* ``raw``: walks the OW S3/MinIO bucket and converts via
  ``omh_shim.convert(source="oura_raw")``. Dedup uses the same pattern with
  ``system="ow:raw"``.

The command no-ops in two situations:

1. ``module.ow`` JheSetting is false (operator-controlled master switch).
2. ``ow.sync_in_progress`` holds a recent ISO timestamp (a previous tick is
   still running). Locks older than ``LOCK_STALE_AFTER`` are treated as
   abandoned (e.g. crashed worker) and force-reclaimed.

Each patient is also polled under a lock of their own (``_patient_lock``), so
``ow_listen`` can poll one patient while a full run is going: a poll of the same
patient waits for the other to finish.

OW connection config (``ow.api_url``, ``ow.api_key``) is read from JheSettings
via ``get_setting()``, matching ``core/views/ow.py``.

``OW_TYPE_TO_CODE`` maps each polled type to the CodeableConcept its
Observations are filed under. Every type is polled for every linked patient,
consented or not, as a patient's own upload is stored
(``core.services.observation_import``): the readings are theirs, and who reads
them is decided when they are read. A type only belongs there once
omh-shim converts it to a schema id JHE can resolve: ``core/utils.py`` resolves
the ``omh`` and ``ieee`` namespaces only, which is why ``heart_rate_variability``
is absent (omh-shim 2.0 dropped the ``local:heart-rate-variability:1.0`` schema
it used to target).

``OW_TYPE_TO_ROUTE`` names the OW route each type is fetched from; a type absent
from it is served by ``timeseries``. The three sleep event types each fetch
``events/sleep`` independently, which keeps one data type mapping to one code.

``OW_TYPE_TO_SHIM_TYPE`` covers the keys that are not omh-shim data types:
``workout`` converts as ``physical_activity``. It needs its own key for its own OW
request and dedupe key.

Resting heart rate is not polled. OW serves it as its own series, but OMH has no
schema for it: filed under heart rate, it could not be told from the heart rate
measured at that instant.

Every reading is filed under the DataSource named after the device or app that
recorded it (``core.services.data_sources``): "Apple Watch", "Garmin", "Google Health
via Apple Health". A device or app writing through OW is one OW data source, so the
timeseries dedupe key names it too, and two of them measuring at the same instant
are both kept.

``TOTAL_TYPES`` are built here rather than converted, because each is a total over
many OW records rather than one of them: ``steps`` is one ``omh:step-count:3.0``
reading per source and local day, from the day totals OW keeps per data source, and
``sleep_duration`` one ``ieee:total-sleep-time:1.0`` reading per source and night,
from the sleep sessions. OW's own daily summaries keep a single source per day, so
they are not read.

OW keeps a value a provider gives per day, such as Google Health's blood oxygen and
respiratory rate, with its day totals and not among its samples. Each is a reading
at the start of its day, as it was when OW kept them as samples (``_samples``).

``OW_TYPE_TO_SERIES`` exists because most keys of ``OW_TYPE_TO_CODE`` are omh-shim
data types, not OW series names, and the two namespaces are not the same. They
happen to agree for most types, which is what makes the disagreement easy to miss:
omh-shim calls them ``body_weight`` and ``body_height`` while OW's SeriesType enum
calls them ``weight`` and ``height``. The ``types`` query parameter and the
timeseries dedupe key use the OW name; the ``convert()`` call keeps the omh-shim name.

``RAW_SUPPORTED_TYPES`` stays heart rate only. Raw mode has never ingested
anything (#746), so it is not widened alongside the normalized types.

Timeseries types outside ``LOOKBACK_TYPES``, steps included, are read by arrival:
each poll reads what OW's sync runs wrote since the patient's last complete read
(``OwPollWatermark``), however long ago it was recorded. OW stores each sync run
with the span of recorded time it wrote per data type (``_SyncRuns``), and the poll
reads those spans. Resuming from the newest reading instead loses what a phone that
syncs late delivers. OW stores a phone's and a cloud account's everyday runs only
with ``PERSIST_LIVE_SYNC_RUNS=true``; without it only the first export of a phone
or account is read this way. A first export is read once it has stored nothing for
``RUN_QUIET``, so a patient's history follows their latest days by some minutes.

``ow.poll_window_days`` (default 1) sets how far back OW is asked for samples.
It only bounds a patient's first poll: after it, a type read by arrival resumes
from its watermark and the others from their newest reading, so a wide window
costs nothing afterwards. Raise it when patients link with device history already
recorded, or pass ``--days`` for a one-off backfill, which reads its window
whatever the watermark says.

``ow.sleep_lookback_days`` (default 7) sets how far back the ``LOOKBACK_TYPES``
are refetched on every poll. See ``Fetcher.lookback``. Day totals and day values
are refetched ``DAY_LOOKBACK`` back.
"""

import hashlib
import logging
import re
import uuid
from collections import namedtuple
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from datetime import timezone as fixed_offset

import requests
from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Coalesce
from django.utils import timezone
from omh_shim import convert

from core.models import (
    OW_USER_ID_SYSTEM,
    CodeableConcept,
    DataSource,
    JheSetting,
    JheUser,
    Observation,
    ObservationIdentifier,
    OwPollWatermark,
)
from core.services.data_sources import source_label
from core.services.jhe_settings import get_setting
from core.services.ow_ingest import list_new_objects, read_object

logger = logging.getLogger(__name__)

POLL_OVERLAP = timedelta(minutes=5)
# How long before the last complete read a sync run may have started and still have written
# after it. A live run is one upload or one pull; a historical one, a phone's first export or
# an account's backfill, can go on for days.
RUN_OVERLAP = {"live": timedelta(hours=1), "historical": timedelta(days=7)}
# How long a historical run must have stored nothing before it is read. It reports in batch
# after batch, each widening the one span it keeps per data type, so it is read once it stops,
# not once per batch.
RUN_QUIET = timedelta(minutes=10)
# The most runs OW lists at once, newest first and with no next page. A list this long may be
# cut short, so the runs are asked for again by the time they wrote over (``_SyncRuns._covering``).
RUN_LIMIT = 200
# Every time a sample can have been recorded at.
RECORDED = (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
# How far back OW's day rows are read on every poll. A value a provider gives per day, Garmin's
# steps or Google Health's blood oxygen, is in no sync run's span, and a row a day costs little.
DAY_LOOKBACK = timedelta(days=90)
DEFAULT_POLL_WINDOW_DAYS = 1
DEFAULT_SLEEP_LOOKBACK_DAYS = 7
PAGE_LIMIT = 1000
MAX_PAGES = 1000
HEART_RATE_CODE = "omh:heart-rate:2.0"
BLOOD_GLUCOSE_CODE = "omh:blood-glucose:4.0"
STEP_COUNT_CODE = "omh:step-count:3.0"
TOTAL_SLEEP_TIME_CODE = "ieee:total-sleep-time:1.0"

OW_TYPE_TO_CODE = {
    "heart_rate": HEART_RATE_CODE,
    "blood_glucose": BLOOD_GLUCOSE_CODE,
    "oxygen_saturation": "omh:oxygen-saturation:2.0",
    "respiratory_rate": "omh:respiratory-rate:2.0",
    "body_temperature": "omh:body-temperature:4.0",
    "body_weight": "omh:body-weight:3.0",
    "body_height": "omh:body-height:2.0",
    "steps": STEP_COUNT_CODE,
    "sleep_episode": "ieee:sleep-episode:1.0",
    "sleep_stage_summary": "ieee:sleep-stage-summary:1.0",
    "time_in_bed": "ieee:time-in-bed:1.0",
    "sleep_duration": TOTAL_SLEEP_TIME_CODE,
    "workout": "ieee:physical-activity:1.0",
}

OW_TYPE_TO_ROUTE = {
    "sleep_episode": "events/sleep",
    "sleep_stage_summary": "events/sleep",
    "time_in_bed": "events/sleep",
    "sleep_duration": "events/sleep",
    "workout": "events/workouts",
}
OW_TYPE_TO_SERIES = {
    "body_weight": "weight",
    "body_height": "height",
}
OW_TYPE_TO_SHIM_TYPE = {
    "workout": "physical_activity",
}
TOTAL_TYPES = {"steps", "sleep_duration"}
# How much earlier than the first night it totals sleep is fetched, so that night is whole:
# a night's sessions start up to a day before it ends, and a local day up to 14 hours before
# the UTC one.
SLEEP_LEAD = timedelta(days=3)
LOOKBACK_TYPES = {
    "sleep_episode",
    "sleep_stage_summary",
    "time_in_bed",
    "sleep_duration",
    "workout",
    "respiratory_rate",
}
NORMALIZED_SYSTEM = "ow:normalized"
RAW_SYSTEM = "ow:raw"
RAW_TRACE_ID_HEART_RATE = "/v2/usercollection/heartrate"
RAW_SUPPORTED_TYPES = {"heart_rate"}
_SYNC_LOCK_KEY = "ow.sync_in_progress"
# A lock older than this is considered abandoned (worker crashed mid-poll)
# and is force-reclaimed by the next tick. Sized at ~2x the default cron
# interval (15 min) so a healthy long-running poll is never preempted.
LOCK_STALE_AFTER = timedelta(minutes=30)

Fetcher = namedtuple("Fetcher", "system records convert dedupe_key source lookback by_arrival", defaults=(None, None))
"""One source of samples.

``system`` is the ObservationIdentifier system its rows are filed under,
``records`` a callable taking (start_time, end_time, spans) and yielding
raw sample dicts, ``convert`` a callable turning one record into the OMH data point stored,
``dedupe_key`` a callable taking one record and returning the string that
identifies it, or None when the record cannot be identified and must be skipped,
and ``source`` a callable naming the DataSource one record is filed under.

``lookback`` replaces the resume watermark with a fixed window when a source
revises records after first publishing them. Oura can update a sleep record
after it is first created, and the watermark would already have advanced past
it, so it would never be fetched again and the upsert would never fire.
Workouts use it too: they sync as late as sleep.
A day's steps and a night's sleep do because each is a total that grows as its
records arrive.
Respiratory rate does because OW files it once per night at the start of sleep
and rewrites that sample in place when Oura revises the night.
A source that only ever appends leaves this None and resumes from the watermark.

``by_arrival`` names the OW series to read by what OW's sync runs wrote since the last
complete read (``OwPollWatermark``), whenever it was recorded: ``records`` is then given
the spans of recorded time to read. A phone that syncs late delivers samples older than
the newest one stored, which resuming from the newest one would never fetch.
"""

Run = namedtuple("Run", "mode ow_api_url ow_api_key codes poll_window backfill")
"""What every patient's poll in one run reads from the settings and the command line."""

# Postgres advisory lock class for "ow_poll is writing this patient"; the patient id is the object.
_PATIENT_LOCK_CLASS = 7534


class IncompleteFetch(Exception):
    """OW did not hand over every page, so what was read is not all there is."""


_ZONE_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")


def _zone(offset):
    """An OW ``zone_offset`` ("-04:00") as a tzinfo, or None when it names none."""
    match = _ZONE_OFFSET.fullmatch(offset or "")
    if not match or int(match[2]) >= 24:
        return None
    sign = -1 if match[1] == "-" else 1
    return fixed_offset(sign * timedelta(hours=int(match[2]), minutes=int(match[3])))


def _iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


def _writer(record):
    """Identify the OW data source that wrote a record, without naming it.

    OW keeps one data source per user, provider, device model and source name, and one
    sample per data source, series and instant. The names are hashed because HealthKit
    names a person's devices after them ("Jan's Apple Watch") and dedupe keys are not
    meant to carry that.
    """
    source = record.get("source")
    if not isinstance(source, dict):
        return ""
    parts = (source.get("provider"), source.get("device"), source.get("source"))
    return hashlib.sha256("|".join(str(part or "") for part in parts).encode()).hexdigest()[:16]


def _label(record):
    """The DataSource name for an OW record, from the source metadata OW puts on it."""
    source = record.get("source")
    if not isinstance(source, dict):
        return source_label()
    return source_label(
        provider=source.get("provider"),
        source_name=source.get("source"),
        device_model=source.get("device"),
        device_type=source.get("device_type"),
    )


def _data_point(schema_id, body):
    """An IEEE 1752.1 data point around a body built here, with the header omh-shim gives."""
    namespace, name, version = schema_id.split(":")
    return {
        "header": {
            "uuid": str(uuid.uuid4()),
            "schema_id": {"namespace": namespace, "name": name, "version": version},
            "source_creation_date_time": _iso(datetime.now(UTC)),
            "modality": "sensed",
        },
        "body": body,
    }


@contextmanager
def _patient_lock(patient):
    """Hold the patient's advisory lock, waiting for any other poll of them to finish.

    Two polls of one patient would read OW alike and write the same rows; the second one
    to take the lock reads only what arrived since the first. The lock is the database
    session's, so a crashed poll releases it.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, %s)", [_PATIENT_LOCK_CLASS, patient.id])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", [_PATIENT_LOCK_CLASS, patient.id])


def _merged(spans):
    """Spans of time in order, with those that touch or overlap joined."""
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class _SyncRuns:
    """Where in recorded time OW wrote each series for one user, from its stored sync runs.

    OW stores a sync run when it starts and again when it ends, and with it, per data type,
    the oldest and newest instant the run wrote (``covered_start``, ``covered_end``). A run
    that ended since the last complete read may hold samples that read missed, wherever in
    time they were recorded. A run that recorded no span cannot be read this way.
    """

    def __init__(self, get, ow_user_id, oldest_read):
        """``get(path, params)`` returns OW's parsed answer or raises IncompleteFetch;
        ``oldest_read`` is the earliest of the patient's complete reads."""
        self._get = get
        self._ow_user_id = ow_user_id
        self._oldest_read = oldest_read
        self._listed = None
        self._written = {}
        # A historical run was still storing, so was left for a later poll.
        self.waiting = False

    def _list(self, scope, covered=None):
        """The newest runs of one scope that may have written since ``oldest_read``, those covering a span if given."""
        params = {"scope": scope, "since": (self._oldest_read - RUN_OVERLAP[scope]).isoformat(), "limit": RUN_LIMIT}
        if covered:
            # OW matches a span strictly inside the range, and one sample's span is an instant.
            params["covered_from"] = (covered[0] - timedelta(seconds=1)).isoformat()
            params["covered_to"] = (covered[1] + timedelta(seconds=1)).isoformat()
        runs = self._get(f"users/{self._ow_user_id}/sync/history", params)
        if not isinstance(runs, list):
            raise IncompleteFetch("sync/history")
        return runs

    def _covering(self, scope, start, end):
        """The runs that wrote between ``start`` and ``end``, and the spans too many wrote in to list them.

        A list OW cut short is asked for again as two halves of the time it covers, down to a
        day. A day more runs wrote in than OW lists is read whole instead.
        """
        runs = self._list(scope, (start, end))
        if len(runs) < RUN_LIMIT:
            return runs, []
        if end - start <= timedelta(days=1):
            return [], [(start, end)]
        middle = start + (end - start) / 2
        early, late = self._covering(scope, start, middle), self._covering(scope, middle, end)
        return early[0] + late[0], early[1] + late[1]

    def _runs(self):
        """Every run that may have written since ``oldest_read``, and the spans to read whole."""
        if self._listed is None:
            listed, whole = {}, []
            for scope in RUN_OVERLAP:
                runs = self._list(scope)
                if len(runs) >= RUN_LIMIT:
                    runs, spans = self._covering(scope, *RECORDED)
                    whole += spans
                listed.update((run["run_key"], run) for run in runs)
            self._listed = list(listed.values()), whole
        return self._listed

    def _spans(self, run_key):
        """{series: [(start, end)]} one run wrote. A fetch task that does not say which series
        it wrote is filed under None: any of them."""
        if run_key not in self._written:
            written = {}
            for entry in self._get(f"sync/history/{run_key}", {}).get("data_types") or []:
                series = {"series": entry.get("data_type"), "task": None}.get(entry.get("kind"), "")
                if series != "" and entry.get("covered_start") and entry.get("covered_end"):
                    written.setdefault(series, []).append(
                        (datetime.fromisoformat(entry["covered_start"]), datetime.fromisoformat(entry["covered_end"]))
                    )
            self._written[run_key] = written
        return self._written[run_key]

    def spans(self, series, read_until, now):
        """The spans of recorded time to read ``series`` over, for what the read at ``read_until`` missed.

        A live run that ended more than ``POLL_OVERLAP`` before that read was read by it. A
        historical run is read once it has stored nothing for ``RUN_QUIET``, and was read by
        that read if it had by then.
        """
        runs, whole = self._runs()
        spans = list(whole)
        for run in runs:
            ended_at = run.get("ended_at") and datetime.fromisoformat(run["ended_at"])
            margin = POLL_OVERLAP
            if run.get("scope") == "historical":
                margin = RUN_QUIET
                if not ended_at or ended_at >= now - RUN_QUIET:
                    self.waiting = True
                    continue
            if ended_at and ended_at < read_until - margin:
                continue
            written = self._spans(run["run_key"])
            spans += written.get(series, []) + written.get(None, [])
        return _merged(spans)


def _local_day(sample):
    """The calendar day a timeseries sample was taken on, in its own offset."""
    return datetime.fromisoformat(sample["timestamp"]).astimezone(_zone(sample.get("zone_offset")) or UTC).date()


def _write_sync_lock(value: str) -> None:
    """Write the ow.sync_in_progress JheSetting and bust the cache."""
    with transaction.atomic():
        setting, _ = JheSetting.objects.select_for_update().update_or_create(
            key=_SYNC_LOCK_KEY,
            defaults={"value_type": "string"},
        )
        setting.set_value("string", value)
        setting.save()
    cache.delete(f"jhe_setting:{_SYNC_LOCK_KEY}")


class Command(BaseCommand):
    help = "Poll Open Wearables for new observations."

    # The patient last polled has a historical sync run still storing: poll them again later.
    waiting = False

    def add_arguments(self, parser):
        parser.add_argument(
            "--patient-id",
            type=int,
            default=None,
            help="Poll only the specified patient (by Patient.id). For debugging/backfill.",
        )
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Override the ow.poll_window_days setting for this run. For backfill.",
        )

    def handle(self, *args, **options):
        if not bool(get_setting("module.ow", False)):
            self.stdout.write("ow_poll skipped: module.ow=false")
            return

        if not self._acquire_lock():
            return

        try:
            self._run_poll(options)
        finally:
            self._release_lock()

    def _acquire_lock(self) -> bool:
        """Acquire ow.sync_in_progress (ISO timestamp). Return False if held.

        Atomic check-and-set under ``select_for_update`` so two concurrent
        cron ticks can't both win. A lock whose timestamp is older than
        ``LOCK_STALE_AFTER`` is treated as abandoned and reclaimed with a
        warning so a crashed previous tick auto-heals.
        """
        now = timezone.now()
        with transaction.atomic():
            setting, _ = JheSetting.objects.select_for_update().get_or_create(
                key=_SYNC_LOCK_KEY,
                defaults={"value_type": "string", "value_string": ""},
            )
            current = setting.get_value() or ""
            if current:
                acquired_at = self._parse_lock_timestamp(current)
                if acquired_at is not None and (now - acquired_at) < LOCK_STALE_AFTER:
                    self.stdout.write(f"ow_poll skipped: ow.sync_in_progress since {current}")
                    return False
                logger.warning(
                    "ow_poll: reclaiming stale ow.sync_in_progress lock (acquired_at=%s)",
                    current,
                )
            setting.set_value("string", now.isoformat())
            setting.save()
        cache.delete(f"jhe_setting:{_SYNC_LOCK_KEY}")
        return True

    def _release_lock(self) -> None:
        _write_sync_lock("")

    @staticmethod
    def _parse_lock_timestamp(value: str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None

    @staticmethod
    def _poll_window(options):
        """How far back to ask OW for samples when a patient has nothing to resume from.

        A patient who links after already wearing a device has no prior Observation,
        so this window is the only thing deciding whether their history is reachable.
        Once they have one, the resume watermark is always the later bound, which is
        why widening this costs nothing on subsequent polls.
        """
        days = options.get("days")
        if days is None:
            try:
                days = int(get_setting("ow.poll_window_days", DEFAULT_POLL_WINDOW_DAYS))
            except (TypeError, ValueError):
                days = DEFAULT_POLL_WINDOW_DAYS
        return timedelta(days=max(days, 1))

    @staticmethod
    def _sleep_lookback():
        """How far back the ``LOOKBACK_TYPES`` are refetched, from ``ow.sleep_lookback_days``."""
        try:
            days = int(get_setting("ow.sleep_lookback_days", DEFAULT_SLEEP_LOOKBACK_DAYS))
        except (TypeError, ValueError):
            days = DEFAULT_SLEEP_LOOKBACK_DAYS
        return timedelta(days=max(days, 1))

    def _run_poll(self, options):
        run = self.prepare(options)
        if run is None:
            return

        users = JheUser.objects.filter(patient_profile__identifiers__system=OW_USER_ID_SYSTEM).distinct()
        patient_id = options.get("patient_id")
        if patient_id is not None:
            users = users.filter(patient_profile__id=patient_id)

        total_created = 0
        for user in users:
            patient = getattr(user, "patient_profile", None)
            if patient is None:
                continue
            total_created += self.poll_patient(patient, run)

        self.stdout.write(
            self.style.SUCCESS(f"OW poll complete (mode={run.mode}). Created {total_created} observations.")
        )

    def prepare(self, options):
        """What every patient's poll needs, or None when the settings do not allow a poll."""
        mode = str(get_setting("ow.ingest_mode", "normalized") or "normalized").lower()
        if mode not in ("normalized", "raw"):
            self.stderr.write(f"ow_poll aborted: unknown ow.ingest_mode '{mode}'")
            return None

        ow_api_url = (get_setting("ow.api_url", "") or "").rstrip("/")
        ow_api_key = get_setting("ow.api_key", "")
        if mode == "normalized" and (not ow_api_url or not ow_api_key):
            self.stderr.write("ow_poll aborted: ow.api_url / ow.api_key not configured")
            return None

        codes = {}
        for ow_type, coding_code in OW_TYPE_TO_CODE.items():
            try:
                codes[ow_type] = CodeableConcept.objects.get(coding_code=coding_code)
            except CodeableConcept.DoesNotExist:
                self.stderr.write(f"CodeableConcept '{coding_code}' not found. Run seed first.")
        if not codes:
            return None

        self._data_sources = {}
        return Run(mode, ow_api_url, ow_api_key, codes, self._poll_window(options), options.get("days") is not None)

    def poll_patient(self, patient, run):
        """Poll one patient for every type, under their lock. Returns how many rows were created."""
        user = patient.jhe_user
        with _patient_lock(patient):
            ow_user_id = patient.get_ow_user_id()
            oldest = OwPollWatermark.objects.filter(patient=patient).order_by("read_until").first()
            syncs = oldest and _SyncRuns(
                lambda path, params: self._get_json(user, run.ow_api_url, run.ow_api_key, path, params),
                ow_user_id,
                oldest.read_until,
            )

            created = 0
            for ow_type, code in run.codes.items():
                try:
                    if run.mode == "normalized":
                        fetcher = self._normalized_fetcher(user, ow_user_id, run.ow_api_url, run.ow_api_key, ow_type)
                    else:
                        fetcher = self._raw_fetcher(user, ow_user_id, ow_type)
                    if fetcher is None:
                        continue
                    created += self._poll_user(user, patient, ow_type, code, fetcher, run, syncs)
                except Exception:
                    logger.exception("ow_poll failed for jhe_user_id=%s type=%s", user.id, ow_type)
            self.waiting = bool(syncs and syncs.waiting)
            return created

    @staticmethod
    def _get_json(user, ow_api_url, ow_api_key, path, params):
        """OW's parsed answer to one GET under ``/api/v1``. Raises IncompleteFetch when there is none."""
        try:
            resp = requests.get(
                f"{ow_api_url}/api/v1/{path}",
                params=params,
                headers={"X-Open-Wearables-API-Key": ow_api_key},
                timeout=30,
            )
        except requests.RequestException as e:
            logger.error("OW request failed for user=%s path=%s: %s", user.id, path, e)
            raise IncompleteFetch(path) from e

        if resp.status_code != 200:
            logger.error("OW error for user=%s path=%s: %s %s", user.id, path, resp.status_code, resp.text[:300])
            raise IncompleteFetch(path)
        return resp.json()

    def _fetch_page(self, user, ow_api_url, ow_api_key, ow_user_id, path, params):
        """Yield every OW record across pages.

        Every OW list route returns the same envelope, so one loop serves them
        all. ``params`` carries whatever that route needs, because the timeseries
        route windows on ``start_time``/``end_time`` while the events and
        summaries routes window on ``start_date``/``end_date``.

        Raises IncompleteFetch, after yielding what it read, when a page cannot be
        read or MAX_PAGES runs out, so a caller never takes part for the whole.
        """
        cursor = None
        for _ in range(MAX_PAGES):
            page_params = dict(params, limit=PAGE_LIMIT)
            if cursor:
                page_params["cursor"] = cursor

            data = self._get_json(user, ow_api_url, ow_api_key, f"users/{ow_user_id}/{path}", page_params)
            records = data.get("data", data) if isinstance(data, dict) else data
            if not isinstance(records, list):
                logger.warning("OW returned non-list payload for user=%s path=%s", user.id, path)
                raise IncompleteFetch(path)
            yield from records

            pagination = data.get("pagination") or {} if isinstance(data, dict) else {}
            next_cursor = pagination.get("next_cursor")
            if not pagination.get("has_more") or not next_cursor or next_cursor == cursor:
                return
            cursor = next_cursor

        logger.warning("OW hit MAX_PAGES for user=%s path=%s", user.id, path)
        raise IncompleteFetch(path)

    def _timeseries_dedupe_key(self, ow_user_id, ow_type, record):
        """Identify one timeseries sample.

        OW timeseries samples carry no id of their own, but OW keeps one sample per
        data source, series and instant, so those and the patient are the natural
        key. The OW user id is part of the key because ObservationIdentifier is
        unique on (system, value) globally, not per patient, so two patients
        reporting the same value at the same instant would otherwise collide and the
        second row would be dropped. The data source is, so a watch and a phone
        measuring at the same instant are both kept. Raw samples name none.

        The series comes off the sample rather than from the data type, because
        the two namespaces differ (see ``OW_TYPE_TO_SERIES``).
        """
        timestamp = record.get("timestamp")
        if not timestamp:
            return None
        series = record.get("type") or OW_TYPE_TO_SERIES.get(ow_type, ow_type)
        writer = _writer(record)
        return f"{ow_user_id}:{series}:{writer}:{timestamp}" if writer else f"{ow_user_id}:{series}:{timestamp}"

    def _event_dedupe_key(self, ow_user_id, ow_type, record):
        """Identify one OW event record.

        Events carry their own id, so it is the natural key. The OW user id is
        prefixed for the same reason as the timeseries key: ObservationIdentifier
        is unique on (system, value) globally rather than per patient. The data
        type is part of the key because one OW record feeds several data types --
        a SleepSession is read as both a sleep episode and a sleep stage summary --
        so the id alone cannot tell those Observations apart.
        """
        record_id = record.get("id")
        if not record_id:
            return None
        return f"{ow_user_id}:{ow_type}:{record_id}"

    def _summary_dedupe_key(self, ow_user_id, ow_type, record):
        """Identify one OW daily summary.

        Summaries carry no id, only the day they summarise, and a patient has one
        summary of a given kind per day.
        """
        day = record.get("date")
        if not day:
            return None
        return f"{ow_user_id}:{ow_type}:{day}"

    def _normalized_fetcher(self, user, ow_user_id, ow_api_url, ow_api_key, ow_type):
        """Samples from whichever OW route serves this data type."""
        if ow_type in TOTAL_TYPES:
            return self._total_fetcher(user, ow_user_id, ow_api_url, ow_api_key, ow_type)
        fetch = lambda path, params: self._fetch_page(user, ow_api_url, ow_api_key, ow_user_id, path, params)
        path = OW_TYPE_TO_ROUTE.get(ow_type, "timeseries")
        series = OW_TYPE_TO_SERIES.get(ow_type, ow_type)
        if path == "timeseries":
            records = lambda start_time, end_time, spans: self._samples(fetch, series, start_time, end_time, spans)
            dedupe_key = lambda record: self._timeseries_dedupe_key(ow_user_id, ow_type, record)
        else:
            records = lambda start_time, end_time, spans: fetch(
                path, {"start_date": start_time.isoformat(), "end_date": end_time.isoformat()}
            )
            if path.startswith("events/"):
                dedupe_key = lambda record: self._event_dedupe_key(ow_user_id, ow_type, record)
            else:
                dedupe_key = lambda record: self._summary_dedupe_key(ow_user_id, ow_type, record)

        shim_type = OW_TYPE_TO_SHIM_TYPE.get(ow_type, ow_type)
        lookback = ow_type in LOOKBACK_TYPES
        return Fetcher(
            system=NORMALIZED_SYSTEM,
            records=records,
            convert=lambda record: convert(source="ow_normalized", data_type=shim_type, sample=record, tz=UTC),
            dedupe_key=dedupe_key,
            source=_label,
            lookback=self._sleep_lookback() if lookback else None,
            by_arrival=series if path == "timeseries" and not lookback else None,
        )

    @staticmethod
    def _timeseries_params(series, start_time, end_time, **more):
        return {"types": series, "start_time": start_time.isoformat(), "end_time": end_time.isoformat(), **more}

    def _samples(self, fetch, series, start_time, end_time, spans):
        """A series' samples recorded from ``start_time`` to ``end_time``, or, given the spans
        sync runs wrote, recorded in those. A span is read a little wide: OW's end is exclusive.

        Then the values a provider gave per day, for every day from ``start_time``'s or
        ``DAY_LOOKBACK`` ago, whichever is earlier. OW's own day rows are its samples again.
        """
        for start, end in [(start_time, end_time)] if spans is None else spans:
            yield from fetch("timeseries", self._timeseries_params(series, start - POLL_OVERLAP, end + POLL_OVERLAP))
        first = min(start_time, end_time - DAY_LOOKBACK) - timedelta(days=1)
        days = self._timeseries_params(series, first, end_time + timedelta(days=1), resolution="1day")
        yield from (row for row in fetch("timeseries", days) if row.get("computed_by") == "provider")

    def _total_fetcher(self, user, ow_user_id, ow_api_url, ow_api_key, ow_type):
        """Each source's daily steps or nightly sleep, totalled from the OW records they come from."""
        fetch = lambda path, params: self._fetch_page(user, ow_api_url, ow_api_key, ow_user_id, path, params)
        if ow_type == "steps":
            days = lambda start_time, end_time: fetch(
                "timeseries", self._timeseries_params("steps", start_time, end_time, resolution="1day")
            )
            return Fetcher(
                system=NORMALIZED_SYSTEM,
                records=lambda start_time, end_time, spans: self._steps_to_total(days, start_time, end_time, spans),
                convert=lambda total: _data_point(
                    STEP_COUNT_CODE,
                    {
                        "step_count": {"value": total["steps"], "unit": "steps"},
                        "effective_time_frame": {"time_interval": total["interval"]},
                    },
                ),
                dedupe_key=lambda total: f"{ow_user_id}:{ow_type}:{total['label']}:{total['day']}",
                source=lambda total: total["label"],
                lookback=DAY_LOOKBACK,
                by_arrival="steps",
            )

        return Fetcher(
            system=NORMALIZED_SYSTEM,
            records=lambda start_time, end_time, spans: self._nightly_sleep(
                fetch(
                    "events/sleep",
                    {"start_date": (start_time - SLEEP_LEAD).isoformat(), "end_date": end_time.isoformat()},
                ),
                start_time.astimezone(UTC).date(),
            ),
            convert=lambda total: _data_point(
                TOTAL_SLEEP_TIME_CODE,
                {
                    "total_sleep_time": {"value": total["seconds"], "unit": "sec"},
                    "effective_time_frame": {"time_interval": total["interval"]},
                },
            ),
            dedupe_key=lambda total: f"{ow_user_id}:{ow_type}:{total['label']}:{total['day']}",
            source=lambda total: total["label"],
            lookback=self._sleep_lookback(),
        )

    def _steps_to_total(self, days, start_time, end_time, spans):
        """Each source's steps for every local day from ``start_time``'s on.

        Given the spans sync runs wrote steps over, the days reach back to the oldest of
        them, however long ago that is: a day that gained steps is totalled again. A day is
        asked for by its date, which is the local one, so a day either side is asked for too.
        """
        first = min([start_time, *(start for start, _end in spans or [])]) - timedelta(days=1)
        return self._daily_steps(days(first, end_time + timedelta(days=1)))

    @staticmethod
    def _daily_steps(rows):
        """Each source's steps per local day.

        ``rows`` are OW's day totals, one per data source and local day: the source's own
        daily total where it reports one, as Garmin does, else the sum of its samples. Two
        data sources under one label, two channels of one device, take the larger total,
        never the sum.
        """
        days = {}
        for row in rows:
            timestamp, value = row.get("timestamp"), row.get("value")
            if not timestamp or value is None:
                continue
            day = _local_day(row)
            label, steps = _label(row), round(value)
            if (day, label) in days and days[day, label]["steps"] >= steps:
                continue
            start = datetime.combine(day, time.min, tzinfo=_zone(row.get("zone_offset")) or UTC)
            days[day, label] = {
                "day": day.isoformat(),
                "label": label,
                "steps": steps,
                "interval": {"start_date_time": _iso(start), "end_date_time": _iso(start + timedelta(days=1))},
            }
        return days.values()

    @staticmethod
    def _nightly_sleep(sessions, first_night):
        """Each source's sleep per night.

        A night is the local day a session ends on. Its total is the time asleep of
        every session of one OW data source ending that day, naps included, over the
        span from the first bedtime to the last waking. Two data sources under one
        label take the larger total. A session of time in bed alone is no sleep. Only
        nights from ``first_night`` on are returned; the caller fetches their
        sessions whole (see ``SLEEP_LEAD``).
        """
        per_writer = {}
        for session in sessions:
            seconds = session.get("sleep_duration_seconds")
            if not seconds or seconds <= 0 or not session.get("start_time") or not session.get("end_time"):
                continue
            zone = _zone(session.get("zone_offset")) or UTC
            start = datetime.fromisoformat(session["start_time"]).astimezone(zone)
            end = datetime.fromisoformat(session["end_time"]).astimezone(zone)
            entry = per_writer.setdefault(
                (end.date(), _writer(session)), {"label": _label(session), "seconds": 0, "start": start, "end": end}
            )
            entry["seconds"] += seconds
            entry["start"] = min(entry["start"], start)
            entry["end"] = max(entry["end"], end)

        nights = {}
        for (night, _writer_id), entry in per_writer.items():
            key = (night, entry["label"])
            if night < first_night or (key in nights and nights[key]["seconds"] >= entry["seconds"]):
                continue
            nights[key] = {
                "day": night.isoformat(),
                "label": entry["label"],
                "seconds": int(entry["seconds"]),
                "interval": {"start_date_time": _iso(entry["start"]), "end_date_time": _iso(entry["end"])},
            }
        return nights.values()

    def _raw_fetcher(self, user, ow_user_id, ow_type):
        """Samples from Oura payloads OW archived to its bucket.

        Returns None for a type raw mode cannot serve, so the caller skips it
        without listing the bucket.
        """
        if ow_type not in RAW_SUPPORTED_TYPES:
            return None
        return Fetcher(
            system=RAW_SYSTEM,
            records=lambda start_time, end_time, spans: self._fetch_raw_objects(user, ow_user_id, start_time),
            convert=lambda record: convert(source="oura_raw", data_type=ow_type, sample=record, tz=UTC),
            dedupe_key=lambda record: self._timeseries_dedupe_key(ow_user_id, ow_type, record),
            source=lambda record: "Oura",
        )

    def _fetch_raw_objects(self, user, ow_user_id, start_time):
        """Yield every record inside the heart-rate S3 objects newer than start_time."""
        try:
            objects = list_new_objects(ow_user_id, start_time)
        except Exception as e:
            logger.error("OW raw S3 list failed for user=%s: %s", user.id, e)
            return

        for obj in objects:
            if RAW_TRACE_ID_HEART_RATE not in obj.key:
                continue
            try:
                payload = read_object(obj.key)
            except Exception:
                logger.warning("Skipping unreadable raw object %s", obj.key, exc_info=True)
                continue
            yield from payload.get("data", [])

    def _poll_user(self, user, patient, ow_type, code, fetcher, run, syncs=None):
        """Ingest one data type for one patient from one source.

        Read by arrival, a first poll, or one given ``--days``, reads the poll window by
        when samples were recorded; later ones read the spans OW's sync runs wrote since
        the last complete read (``syncs``). Only a complete read moves the watermark.
        """
        end_time = timezone.now()
        spans = None
        watermark = None
        if fetcher.by_arrival and syncs is not None and not run.backfill:
            watermark = OwPollWatermark.objects.filter(patient=patient, ow_type=ow_type).first()
        if fetcher.by_arrival and watermark is None:
            start_time = end_time - max(fetcher.lookback or timedelta(0), run.poll_window)
        elif fetcher.by_arrival:
            start_time = end_time - (fetcher.lookback or timedelta(0))
        elif fetcher.lookback is None:
            start_time = self._resume_start_time(patient, code, fetcher.system, end_time - run.poll_window)
        else:
            start_time = end_time - max(fetcher.lookback, run.poll_window)

        created = 0
        try:
            if watermark is not None:
                spans = syncs.spans(fetcher.by_arrival, watermark.read_until, end_time)
            for record in fetcher.records(start_time, end_time, spans):
                try:
                    omh_record = fetcher.convert(record)
                except Exception:
                    logger.warning("Skipping unconvertible record for user=%s type=%s", user.id, ow_type, exc_info=True)
                    continue

                identifier = fetcher.dedupe_key(record)
                if not identifier:
                    continue

                data_source = self._data_source(fetcher.source(record))
                if self._save_observation(patient, code, data_source, omh_record, fetcher.system, identifier):
                    created += 1
        except IncompleteFetch:
            logger.warning("Incomplete OW read for user=%s type=%s, read again next poll", user.id, ow_type)
            return created

        if fetcher.by_arrival:
            OwPollWatermark.objects.update_or_create(
                patient=patient, ow_type=ow_type, defaults={"read_until": end_time}
            )

        logger.info("Poll completed for jhe_user=%s patient=%s created=%d", user.id, patient.id, created)
        return created

    def _data_source(self, name):
        """The DataSource named ``name``, created the first time a reading names it."""
        if name not in self._data_sources:
            self._data_sources[name] = DataSource.objects.filter(name=name).order_by(
                "id"
            ).first() or DataSource.objects.create(name=name, type="personal_device")
        return self._data_sources[name]

    def _resume_start_time(self, patient, code, system, window_start):
        """Return the time this poll should ask OW from.

        Resuming from the most recent ingested row avoids refetching the whole
        window every tick. POLL_OVERLAP is subtracted so a sample written on the
        boundary of the previous run is not missed.

        Sample time, not write time: Oura sleep only syncs when the patient opens
        the app, so a night can arrive after rows measured later were already
        written. Resuming from the write time would skip it permanently.

        An interval-shaped body populates ``effective_period_start`` and leaves
        ``effective_date_time`` null, so the two are coalesced. Ordering on the
        raw column instead would sort nulls first under a descending Postgres
        sort, pinning the watermark to whichever interval row happened to exist.
        """
        sample_time = Coalesce("effective_date_time", "effective_period_start")
        last_obs = (
            Observation.objects.filter(
                subject_patient=patient,
                codeable_concept=code,
                identifiers__system=system,
            )
            .annotate(sample_time=sample_time)
            .exclude(sample_time=None)
            .order_by("-sample_time")
            .first()
        )
        if not last_obs:
            return window_start
        return max(window_start, last_obs.sample_time - POLL_OVERLAP)

    def _save_observation(self, patient, code, data_source, omh_record, system, value):
        """Create one Observation and its dedupe identifier, or overwrite the existing one.

        Last write wins: Oura can update a sleep record after it is first created,
        so a record whose key is already stored replaces the stored body rather
        than being skipped. An unchanged body is left alone: the header's uuid and
        creation time are regenerated on every convert, so rewriting it would bump
        ``last_updated`` on every tick of the lookback window.

        Returns True only when a row was created. A concurrent tick can win the
        race between the lookup and the insert, so IntegrityError is treated as
        already-ingested rather than an error. Any other failure, on create or
        update, is logged and the record skipped, so the rest of the poll still lands.

        The lookup is scoped to the patient so a key already stored on another
        patient's row, for example after an OW link moved between patients, is never
        overwritten: the second insert hits the unique constraint and is skipped.
        """
        try:
            with transaction.atomic():
                existing = (
                    Observation.objects.filter(
                        subject_patient=patient, identifiers__system=system, identifiers__value=value
                    )
                    .order_by("id")
                    .first()
                )
                if existing is not None:
                    if existing.omh_data.get("body") == omh_record.get("body"):
                        return False
                    existing.omh_data = omh_record
                    existing.save()
                    return False

                obs = Observation.objects.create(
                    subject_patient=patient,
                    codeable_concept=code,
                    data_source=data_source,
                    omh_data=omh_record,
                    status="final",
                )
                ObservationIdentifier.objects.create(
                    observation=obs,
                    system=system,
                    value=value,
                )
            return True
        except IntegrityError:
            return False
        except Exception:
            logger.warning(
                "Failed to persist observation for patient=%s identifier=%s",
                patient.id,
                value,
                exc_info=True,
            )
            return False
