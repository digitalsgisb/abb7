#!/usr/bin/python3
import RPi.GPIO as GPIO
import time
from datetime import datetime, timedelta
import json
import os
import threading
import paho.mqtt.client as mqtt
import requests
#dell and afiq was here
from abb7_downtime_session import empty_session, transition as downtime_transition
from abb7_downtime_session import pause as pause_downtime, resume as resume_downtime, derived_mode
import abb7_rest_schedule as rest_schedule
import abb7_hourly_plan as hourly_plan

from abb7_persistence import ABB7OutboxSender, ABB7SQLiteStore
from abb7_shift_schedule import (
    calculate_shift_end_datetime,
    calculate_shift_start_datetime,
    coerce_bool,
    hour_slot_for_shift_end,
)

# ==========================================
# PIN CONFIGURATION & SETUP
# ==========================================
SENSOR_PIN = 17

GPIO.setmode(GPIO.BCM)
GPIO.setup(SENSOR_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)

# ==========================================
# GLOBAL VARIABLES & COUNTERS
# ==========================================
# Shift Totals
run_time = loading_time = delay_time = downtime = 0.0
total_rest_time = planned_stop_time = model_change_time = total_machine_time = 0.0

# Real Operating Time (resets on shift end and model change)
real_operating_time = 0.0
# Total Real Operating Time (resets on shift end ONLY)
total_real_operating_time = 0.0
# Tracks active time for the current batch (resets on model change & shift end)
batch_run_time = 0.0 

# Output Trackers
total_output = 0            # Product count (resets on model change)
shift_total_output = 0      # Total product count (resets on shift end only)
hourly_output = 0 
total_rejects = 0           # Sum of dashboard rejects received via MQTT

# Hourly Trackers
hourly_rest_time = 0.0
lost_time_this_hour = 0.0 
base_time_this_hour = 0.0   # Accurately tracks base time even if model changes mid-hour
# Fixed hourly plan: planned seconds (rest, planned stop, model change) in the running segment, and when it started.
hourly_plan_state = {"planned_lost": 0.0, "segment_started_at": None}

# Sensor & Cycle Trackers
sensor_blocked = True
blockage_start_time = 0.0
current_cycle_time = 0.0

# Non-blocking sensor stabilization
raw_sensor_state = 0
stable_sensor_state = 0
sensor_state_change_time = 0.0
STABILIZATION_TIME = 2.0

# Trigger to bypass LOADING state and jump straight to DELAY
force_delay = False

# ==========================================
# MQTT & GOOGLE SHEETS CONFIGURATION
# ==========================================
LINE_CODE = "ABB7"
PRODUCTION_DAY_BOUNDARY_HOUR = 8
SHIFT_ENTRY_GRACE_MINUTES = 30
MQTT_BROKER = "localhost"
MQTT_PORT = 1883
MQTT_TOPIC_DATA = "sensor2/data"
MQTT_TOPIC_STATUS = "abb7/status"

# Node-RED Topics
MQTT_TOPIC_SHIFT_FORM = "nodered/newshift"
MQTT_TOPIC_SETUP = "nodered/modeltarget" 
MQTT_TOPIC_NR_REJECT = "nodered/reject"
MQTT_TOPIC_NR_DOWNTIME = "nodered/downtime"
MQTT_TOPIC_NR_ENDSHIFT = "nodered/endshift" 
MQTT_TOPIC_MODE = "nodered/mode"
MQTT_TOPIC_PARAM_CONDITION = "noderedparam/condition"

# NEW: Topic to handle manual count adjustments (+1 / -1)
MQTT_TOPIC_ADJUST_COUNT = "nodered/adjust_count"
# Smart Checksheet only (password checked there): end the active shift now and start a new one.
# Deliberately not nodered/endshift, so the Node-RED OEE flow is not reset a second time.
MQTT_TOPIC_SHIFT_OVERRIDE = "checksheet/shift_override"
# Smart Checksheet only: the running shift's fixed rest times. The Pi rests by its own clock (abb7_rest_schedule.py).
MQTT_TOPIC_REST_SCHEDULE = "checksheet/rest_schedule"

# Live PRS dashboard topics
MQTT_TOPIC_LIVE_HOURLY = "smartchecksheet/hourly"
MQTT_TOPIC_LIVE_SNAPSHOT = "smartchecksheet/live"

# Google Sheets Web App URL
WEB_APP_URL = "https://script.google.com/macros/s/AKfycbyU_LinljdxsOlPq5buYHSbVcpS5QBRlOVLjWxYYlT1liOuE0Wp0KaUyg78pSPX7nfV/exec"

# SQLite recovery/outbox configuration. The API sender is intentionally OFF
# until ABB7_API_ENABLED=true and the future Express endpoint is configured.
SCRIPT_DIRECTORY = os.path.dirname(os.path.abspath(__file__))
SQLITE_DATABASE_PATH = os.environ.get(
    "ABB7_SQLITE_PATH",
    os.path.join(SCRIPT_DIRECTORY, "runtime", "abb7_state.db"),
)
TRUSTED_API_ENABLED = os.environ.get("ABB7_API_ENABLED", "false").lower() in {
    "1", "true", "yes", "on"
}
TRUSTED_API_EVENTS_URL = os.environ.get("ABB7_API_EVENTS_URL", "")
TRUSTED_API_KEY = os.environ.get("ABB7_API_KEY", "")
STATE_CHECKPOINT_INTERVAL_SECONDS = 5.0

# ==========================================
# STATE & SHIFT MANAGEMENT
# ==========================================
STATUS_RUN = 0
STATUS_LOADING = 1
STATUS_DELAY = 2
STATUS_REST = 3
STATUS_DOWN = 4
STATUS_PLANNED_STOP = 5
STATUS_MODEL_CHANGE = 6
STATUS_WAITING_FOR_SHIFT = 7

MODE_NORMAL = "NORMAL"
MODE_DOWN = "DOWN"
MODE_MODEL_CHANGE = "MODEL CHANGE"
MODE_REST = "REST"
MODE_PLANNED_STOP = "PLANNED STOP"

current_mode = MODE_NORMAL
current_status = STATUS_RUN
previous_status = STATUS_RUN # For debug state change tracking
last_sent_hour = -1
last_live_snapshot_publish = 0.0
last_runtime_checkpoint = 0.0
recovered_from_sqlite = False
shift_entry_window_started_at = None
shift_entry_window_ends_at = None
pending_shift_form = None
downtime_session = empty_session()
# Fixed rest: the schedule from the checksheet and the rest under way.
rest_schedule_data = None
rest_state = rest_schedule.empty_rest()
shift_state_lock = threading.RLock()
last_production_day = (datetime.now() - timedelta(hours=PRODUCTION_DAY_BOUNDARY_HOUR)).date()

# Initialized with "NO PROD" so it displays correctly on startup
current_shift = {
    "shift_id": "NO PROD", "line": "NO PROD", "date": "NO PROD", "shift": "NO PROD", "group": "-",
    "model": "NO PROD", "lot_number": "NO PROD", "target": 0, "standard_cycle": 1.0,
    "supervisor": "-", "leader": "-", "workingTime": "-", "overtime": False,
    "scheduled_end_at": None,
    "forming": "-", "waterjet": "-", "assembly": "-", "quality": "-"
}

google_sheets_queue = [] 

# Open the local SQLite file before connecting to MQTT. If the disk/path has a
# problem, the original production flow can still run while clearly reporting
# that recovery protection is unavailable.
persistence_store = None
outbox_sender = None
try:
    persistence_store = ABB7SQLiteStore(SQLITE_DATABASE_PATH)
    outbox_sender = ABB7OutboxSender(
        store=persistence_store,
        api_url=TRUSTED_API_EVENTS_URL,
        api_key=TRUSTED_API_KEY,
        enabled=TRUSTED_API_ENABLED,
    )
except Exception as exc:
    print(f"[SQLITE CRITICAL] Persistence disabled; original flow continues: {exc}")

# Helper to safely convert string payload numbers to integers
def safe_int(val):
    try: return int(val)
    except (ValueError, TypeError): return 0

def get_hour_slot(dt=None):
    if dt is None:
        dt = datetime.now()
    start_hour = dt.hour
    end_hour = (start_hour + 1) % 24
    return f"{start_hour}.00-{end_hour}.00"


def get_current_shift_end_datetime():
    """Return the active shift's local scheduled end, or None when unavailable."""

    if current_shift.get("shift_id") == "NO PROD":
        return None

    stored_end = current_shift.get("scheduled_end_at")
    if stored_end:
        try:
            return datetime.fromisoformat(stored_end)
        except (TypeError, ValueError):
            print(f"[SCHEDULE WARNING] Invalid saved shift end: {stored_end!r}")

    try:
        shift_end = calculate_shift_end_datetime(
            current_shift.get("date"),
            current_shift.get("shift"),
            current_shift.get("overtime", False),
            current_shift.get("workingTime"),
        )
        current_shift["scheduled_end_at"] = shift_end.isoformat()
        return shift_end
    except ValueError as exc:
        print(f"[SCHEDULE ERROR] Cannot calculate shift end: {exc}")
        return None


def build_runtime_snapshot():
    """Copy the important in-memory values into one SQLite-safe dictionary."""

    return {
        "schema_version": 1,
        "current_shift": dict(current_shift),
        "pending_shift_form": pending_shift_form,
        "downtime_session": downtime_session,
        "rest_schedule": rest_schedule_data,
        "rest_state": rest_state,
        "current_mode": current_mode,
        "current_status": current_status,
        "last_sent_hour": last_sent_hour,
        "sensor_blocked": sensor_blocked,
        "force_delay": force_delay,
        "shift_entry_window": {
            "started_at": shift_entry_window_started_at,
            "ends_at": shift_entry_window_ends_at,
        },
        "counters": {
            "total_output": total_output,
            "shift_total_output": shift_total_output,
            "hourly_output": hourly_output,
            "total_rejects": total_rejects,
        },
        "cycle": {
            "current_cycle_time": current_cycle_time,
        },
        "timers": {
            "run_time": run_time,
            "loading_time": loading_time,
            "delay_time": delay_time,
            "downtime": downtime,
            "total_rest_time": total_rest_time,
            "planned_stop_time": planned_stop_time,
            "model_change_time": model_change_time,
            "total_machine_time": total_machine_time,
            "real_operating_time": real_operating_time,
            "total_real_operating_time": total_real_operating_time,
            "batch_run_time": batch_run_time,
            "hourly_rest_time": hourly_rest_time,
            "lost_time_this_hour": lost_time_this_hour,
            "base_time_this_hour": base_time_this_hour,
            "planned_lost_this_hour": hourly_plan_state["planned_lost"],
            "segment_started_at": hourly_plan_state["segment_started_at"],
        },
        "saved_at": datetime.now().astimezone().isoformat(),
    }


def runtime_state_status():
    if current_shift.get("shift_id") == "NO PROD":
        return "NO_PROD"
    return "ACTIVE"


def checkpoint_runtime_state(force=False, reason="periodic"):
    """Persist the latest state without allowing disk errors to stop counting."""

    global last_runtime_checkpoint

    if persistence_store is None:
        return False

    now = time.time()
    if not force and now - last_runtime_checkpoint < STATE_CHECKPOINT_INTERVAL_SECONDS:
        return True

    try:
        persistence_store.save_runtime_state(
            LINE_CODE,
            build_runtime_snapshot(),
            runtime_state_status(),
        )
        last_runtime_checkpoint = now
        return True
    except Exception as exc:
        print(f"[SQLITE ERROR] Runtime checkpoint failed ({reason}): {exc}")
        return False


def checkpoint_and_queue_event(event_type, payload, shift_id=None, event_id=None):
    """Save an important event and its matching state as one transaction."""

    global last_runtime_checkpoint

    if persistence_store is None:
        print(f"[SQLITE ERROR] Cannot queue {event_type}; persistence is unavailable.")
        return None

    source_shift_id = shift_id or current_shift.get("shift_id", "NO PROD")
    try:
        stable_event_id = persistence_store.save_state_and_enqueue(
            line_code=LINE_CODE,
            state=build_runtime_snapshot(),
            state_status=runtime_state_status(),
            event_type=event_type,
            shift_id=source_shift_id,
            payload=payload,
            event_id=event_id,
            occurred_at=datetime.now().astimezone().isoformat(),
        )
        last_runtime_checkpoint = time.time()
        print(f"[SQLITE] Queued {event_type} ({stable_event_id}).")
        return stable_event_id
    except Exception as exc:
        print(f"[SQLITE ERROR] Failed to queue {event_type}: {exc}")
        return None


def restore_runtime_state():
    """Restore the last ABB7 snapshot after a Python or Raspberry Pi restart."""

    global run_time, loading_time, delay_time, downtime
    global total_rest_time, planned_stop_time, model_change_time, total_machine_time
    global real_operating_time, total_real_operating_time, batch_run_time
    global total_output, shift_total_output, hourly_output, total_rejects
    global hourly_rest_time, lost_time_this_hour, base_time_this_hour
    global current_cycle_time, current_mode, current_status
    global last_sent_hour, current_shift, pending_shift_form, downtime_session
    global sensor_blocked, force_delay, recovered_from_sqlite
    global shift_entry_window_started_at, shift_entry_window_ends_at
    global rest_schedule_data, rest_state

    if persistence_store is None:
        return False

    try:
        snapshot = persistence_store.load_runtime_state(LINE_CODE)
    except Exception as exc:
        print(f"[SQLITE ERROR] Could not read recovery state: {exc}")
        return False

    if snapshot is None:
        print("[SQLITE] No previous ABB7 state found. Starting with current defaults.")
        checkpoint_runtime_state(force=True, reason="first startup")
        return False

    downtime_session = snapshot.get("downtime_session") or empty_session()
    rest_schedule_data = snapshot.get("rest_schedule") if isinstance(snapshot.get("rest_schedule"), dict) else None
    rest_state = snapshot.get("rest_state") if isinstance(snapshot.get("rest_state"), dict) else rest_schedule.empty_rest()
    pending_shift_form = snapshot.get("pending_shift_form")
    if not isinstance(pending_shift_form, dict):
        pending_shift_form = None
    restored_shift = snapshot.get("current_shift", {})
    if isinstance(restored_shift, dict):
        current_shift.update(restored_shift)

    counters = snapshot.get("counters", {})
    timers = snapshot.get("timers", {})
    cycle = snapshot.get("cycle", {})
    entry_window = snapshot.get("shift_entry_window", {})

    total_output = int(counters.get("total_output", 0))
    shift_total_output = int(counters.get("shift_total_output", 0))
    hourly_output = int(counters.get("hourly_output", 0))
    total_rejects = int(counters.get("total_rejects", 0))
    current_cycle_time = float(cycle.get("current_cycle_time", 0.0))

    run_time = float(timers.get("run_time", 0.0))
    loading_time = float(timers.get("loading_time", 0.0))
    delay_time = float(timers.get("delay_time", 0.0))
    downtime = float(timers.get("downtime", 0.0))
    total_rest_time = float(timers.get("total_rest_time", 0.0))
    planned_stop_time = float(timers.get("planned_stop_time", 0.0))
    model_change_time = float(timers.get("model_change_time", 0.0))
    total_machine_time = float(timers.get("total_machine_time", 0.0))
    real_operating_time = float(timers.get("real_operating_time", 0.0))
    total_real_operating_time = float(timers.get("total_real_operating_time", 0.0))
    batch_run_time = float(timers.get("batch_run_time", 0.0))
    hourly_rest_time = float(timers.get("hourly_rest_time", 0.0))
    lost_time_this_hour = float(timers.get("lost_time_this_hour", 0.0))
    base_time_this_hour = float(timers.get("base_time_this_hour", 0.0))
    hourly_plan_state.update(planned_lost=float(timers.get("planned_lost_this_hour", 0.0)), segment_started_at=timers.get("segment_started_at"))

    current_mode = str(snapshot.get("current_mode", MODE_NORMAL))
    current_status = int(snapshot.get("current_status", STATUS_RUN))
    last_sent_hour = int(snapshot.get("last_sent_hour", -1))
    force_delay = bool(snapshot.get("force_delay", False))
    shift_entry_window_started_at = entry_window.get("started_at")
    shift_entry_window_ends_at = entry_window.get("ends_at")

    # Starting blocked avoids counting a product twice when the sensor happens
    # to be physically blocked during the reboot.
    sensor_blocked = True
    recovered_from_sqlite = True

    print(
        "[SQLITE] Restored ABB7 state: "
        f"Shift={current_shift.get('shift_id')} | "
        f"Hourly={hourly_output} | Model={total_output} | Shift Total={shift_total_output}"
    )
    print(
        f"[SQLITE] Snapshot time: {snapshot.get('_sqlite_updated_at')} | "
        "Sensor starts safely blocked until a clear signal is observed."
    )
    return True

def reset_production_runtime_counters():
    global run_time, loading_time, delay_time, downtime, total_rest_time, planned_stop_time, model_change_time
    global total_machine_time, total_output, hourly_output, hourly_rest_time, lost_time_this_hour, base_time_this_hour, sensor_blocked
    global shift_total_output, total_rejects, current_cycle_time, real_operating_time, total_real_operating_time
    global batch_run_time, last_sent_hour

    run_time = loading_time = delay_time = downtime = 0.0
    total_rest_time = planned_stop_time = model_change_time = total_machine_time = 0.0
    total_output = hourly_output = shift_total_output = total_rejects = 0
    hourly_rest_time = lost_time_this_hour = base_time_this_hour = 0.0
    hourly_plan_state.update(planned_lost=0.0, segment_started_at=None)
    real_operating_time = total_real_operating_time = current_cycle_time = batch_run_time = 0.0
    sensor_blocked = True
    last_sent_hour = -1


def parse_shift_entry_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def shift_entry_window_is_active(moment=None):
    moment = moment or datetime.now()
    window_end = parse_shift_entry_datetime(shift_entry_window_ends_at)
    return window_end is not None and moment < window_end


def clear_shift_entry_window(save_checkpoint=False):
    global shift_entry_window_started_at, shift_entry_window_ends_at

    shift_entry_window_started_at = None
    shift_entry_window_ends_at = None
    if save_checkpoint:
        checkpoint_runtime_state(force=True, reason="shift entry window cleared")


def start_shift_entry_window(boundary_time):
    """Temporarily buffer production while waiting for the next shift form."""

    global shift_entry_window_started_at, shift_entry_window_ends_at

    window_end = boundary_time + timedelta(minutes=SHIFT_ENTRY_GRACE_MINUTES)
    if datetime.now() >= window_end:
        clear_shift_entry_window()
        return False

    shift_entry_window_started_at = boundary_time.isoformat()
    shift_entry_window_ends_at = window_end.isoformat()
    checkpoint_runtime_state(force=True, reason="shift entry window started")
    print(
        "[SHIFT BUFFER] Waiting for the next shift form until "
        f"{window_end.strftime('%Y-%m-%d %I:%M %p')}. "
        "Production counters and timers are being buffered."
    )
    return True


def expire_shift_entry_window(moment=None):
    """Discard unassigned production when the 30-minute entry window expires."""

    moment = moment or datetime.now()
    window_end = parse_shift_entry_datetime(shift_entry_window_ends_at)
    if window_end is None or moment < window_end:
        return False

    print(
        "[SHIFT BUFFER] No shift form was received within "
        f"{SHIFT_ENTRY_GRACE_MINUTES} minutes. "
        f"Discarding {shift_total_output} unassigned product(s) and returning to NO PROD."
    )
    reset_production_runtime_counters()
    clear_shift_entry_window()
    checkpoint_runtime_state(force=True, reason="shift entry window expired")
    return True


def reset_shift_data(save_checkpoint=True):
    global current_shift, current_mode, rest_state
    rest_state = rest_schedule.empty_rest()
    if globals().get("downtime_session", {}).get("status") in {"running", "stopped"}:
        process_downtime_command({"action": "shift_end"}, automatic=True)
    current_mode = "NORMAL"

    print("\n[EVENT] Executing Shift Data Reset...")
    reset_production_runtime_counters()
    clear_shift_entry_window()

    # Revert the shift details back to NO PROD
    current_shift = {
        "shift_id": "NO PROD", "line": "NO PROD", "date": "NO PROD", "shift": "NO PROD", "group": "-",
        "model": "NO PROD", "lot_number": "NO PROD", "target": 0, "standard_cycle": 1.0,
        "supervisor": "-", "leader": "-", "workingTime": "-", "overtime": False,
        "scheduled_end_at": None,
        "forming": "-", "waterjet": "-", "assembly": "-", "quality": "-"
    }
    if save_checkpoint:
        checkpoint_runtime_state(force=True, reason="shift reset")


def production_day_key(moment):
    """Return the production date for an 08:00-to-08:00 operating day."""

    return (moment - timedelta(hours=PRODUCTION_DAY_BOUNDARY_HOUR)).date()


def current_shift_matches_production_day(moment):
    """Return True only when the active shift belongs to this production day."""

    if current_shift.get("shift_id") == "NO PROD":
        return False

    shift_date_value = current_shift.get("date")
    if isinstance(shift_date_value, datetime):
        shift_date = shift_date_value.date()
    else:
        shift_date = None
        for date_format in ("%Y-%m-%d", "%Y%m%d"):
            try:
                shift_date = datetime.strptime(
                    str(shift_date_value or "").strip(),
                    date_format,
                ).date()
                break
            except ValueError:
                continue
    return shift_date == production_day_key(moment)


def force_production_day_reset(moment=None):
    """Reset production counters at 08:00 without discarding today's Day form."""

    global last_sent_hour

    moment = moment or datetime.now()
    boundary_time = moment.replace(
        hour=PRODUCTION_DAY_BOUNDARY_HOUR,
        minute=0,
        second=0,
        microsecond=0,
    )
    buffered_from = parse_shift_entry_datetime(shift_entry_window_started_at)
    if (
        current_shift.get("shift_id") == "NO PROD"
        and shift_entry_window_is_active(moment)
        and buffered_from == boundary_time
    ):
        print(
            "\n[SYSTEM] 08:00 production-day boundary was already handled "
            "by the active shift-entry buffer."
        )
        return

    preserve_day_shift = (
        str(current_shift.get("shift", "")).strip().upper() == "DAY"
        and current_shift_matches_production_day(moment)
    )

    print(
        "\n[SYSTEM] 08:00 production-day boundary reached. "
        "Forcing a clean counter reset."
    )
    if preserve_day_shift:
        reset_production_runtime_counters()
        clear_shift_entry_window()
        # Prevent an empty 07:00-08:00 row during the remaining boundary minute.
        last_sent_hour = moment.hour
        checkpoint_runtime_state(force=True, reason="08:00 production-day reset")
        print("[SYSTEM] Today's Day shift configuration was preserved.")
    else:
        reset_shift_data()
        start_shift_entry_window(boundary_time)
        print("[SYSTEM] Previous shift context cleared; waiting for a new shift form.")


def reset_stale_shift_after_startup(moment=None):
    """Clear a restored shift that belongs to an earlier production day."""

    moment = moment or datetime.now()
    if (
        current_shift.get("shift_id") != "NO PROD"
        and not current_shift_matches_production_day(moment)
    ):
        scheduled_shift_end = get_current_shift_end_datetime()
        if scheduled_shift_end is not None and moment >= scheduled_shift_end:
            print(
                "\n[SYSTEM] Restored shift passed its scheduled end while the "
                "tracker was offline. Closing it before counting resumes."
            )
            execute_end_shift(
                hour_slot_override=hour_slot_for_shift_end(scheduled_shift_end),
                end_reason="MISSED SCHEDULED SHIFT END RECOVERED AT STARTUP",
            )
            start_shift_entry_window(scheduled_shift_end)
            return True
        print(
            "\n[SYSTEM] Restored shift belongs to an earlier production day. "
            "Its end time is unavailable, so its stale context will be cleared."
        )
        reset_shift_data()
        return True
    return False


def execute_end_shift(hour_slot_override=None, end_reason="MANUAL SHIFT END"):
    if downtime_session.get("status") in {"running", "stopped"}:
        process_downtime_command({"action": "shift_end"}, automatic=True)
    ending_shift_id = current_shift["shift_id"]
    ending_form = dict(current_shift)

    # If there is no active shift, skip the PDF but STILL reset the timers
    if ending_shift_id == "NO PROD":
        print("\n[EVENT] No active shift. Skipping PDF generation, but resetting background timers.")
        reset_shift_data()
    else:
        print(f"\n[EVENT] End Shift Triggered!")
        has_unfinalized_hour = (
            hourly_output != 0
            or base_time_this_hour >= 0.5
            or lost_time_this_hour >= 0.5
            or hourly_rest_time >= 0.5
        )
        if has_unfinalized_hour:
            final_slot = hour_slot_override or hour_slot_for_shift_end(datetime.now())
            push_hourly_to_sheets(
                is_model_change=False,
                hour_slot_override=final_slot,
                reason_override=f"{end_reason} FINALIZATION",
            )
        else:
            print("[EVENT] No unfinalized hourly values remain at shift end.")

        ending_event = {
            "shift_id": ending_shift_id,
            "line_code": LINE_CODE,
            "source_line": current_shift.get("line"),
            "model": current_shift.get("model"),
            "lot_number": current_shift.get("lot_number"),
            "overtime": current_shift.get("overtime", False),
            "scheduled_end_at": current_shift.get("scheduled_end_at"),
            "shift_total_output": shift_total_output,
            "model_total_output": total_output,
            "total_rejects": total_rejects,
            "end_reason": end_reason,
            "ended_at": datetime.now().astimezone().isoformat(),
        }

        # First update the Python variables, then atomically persist that reset
        # state together with the shift.ended event.
        reset_shift_data(save_checkpoint=False)
        checkpoint_and_queue_event(
            "shift.ended",
            ending_event,
            shift_id=ending_shift_id,
        )

        # This is added after the final hourly row. The Google queue therefore
        # writes all rows first and asks Apps Script for the PDF last.
        google_sheets_queue.append({
            "action": "GENERATE_PDF",
            "shift_id": ending_shift_id,
        })
        print(f"[GOOGLE QUEUE] PDF generation queued for Shift: {ending_shift_id}.")
        publish_shift_form_result("ended", ending_form)

def current_segment_plan(now=None, closing=False, standard=False):
    """(plan, segment end) under the fixed-plan rule; the shift's own start and end bound the hour."""
    return hourly_plan.segment_plan(
        now or datetime.now(), hourly_plan_state["segment_started_at"],
        current_shift.get("scheduled_start_at"), get_current_shift_end_datetime(),
        hourly_plan_state["planned_lost"], current_shift.get("standard_cycle", 1.0),
        closing=closing, standard=standard)


def close_segment_for_setup(data):
    """A new model or lot gets its own hourly row: close the running one under the old model/lot first."""
    if current_shift.get("shift_id") == "NO PROD":
        return
    old_model, old_lot = current_shift.get("model"), current_shift.get("lot_number")
    new_model = data.get("model", old_model) if "model" in data else old_model
    new_lot = data.get("lot_number", old_lot) if "lot_number" in data else old_lot
    if (new_model, new_lot) == (old_model, old_lot) or str(old_model or "-").strip().upper() in ("-", "", "NO PROD", "PENDING", "UNKNOWN"):
        return
    # Nothing made yet under the old model/lot: no row. The time (changeover included) belongs to the new one.
    if hourly_output <= 0:
        if new_model != old_model:
            reset_model_counters()
        return
    if new_model != old_model:
        push_hourly_to_sheets(is_model_change=True, reason_override="MODEL CHANGE")
    else:
        push_hourly_to_sheets(hour_slot_override=get_hour_slot(), reason_override="LOT CHANGE")


def reset_model_counters():
    """The per-model totals start again for a new model (what push_hourly_to_sheets does on a model change)."""
    global batch_run_time, real_operating_time, total_output
    print("[EVENT] New model -> Resetting Total Output and Real Operating Time to 0.")
    total_output = 0
    batch_run_time = 0.0
    real_operating_time = 0.0


def push_hourly_to_sheets(
    is_model_change=False,
    hour_slot_override=None,
    reason_override=None,
):
    global hourly_output, lost_time_this_hour, base_time_this_hour, total_output
    global hourly_rest_time, batch_run_time, real_operating_time, last_sent_hour
    
    std_cycle = current_shift.get("standard_cycle", 1.0)
    
    # Calculate exact available time for THIS specific model in THIS specific hour
    base_minutes = base_time_this_hour / 60.0
    lost_minutes = lost_time_this_hour / 60.0
    available_minutes = max(0.0, base_minutes - lost_minutes)
    
    # Fixed plan: minutes of this hour/segment inside the shift, less planned time only (see the hourly_plan module).
    plan_output, plan_segment_end = current_segment_plan(closing=bool(hour_slot_override or is_model_change), standard=not (hour_slot_override or is_model_change))
    now = datetime.now()
    
    if hour_slot_override:
        h_slot = hour_slot_override
        reason = reason_override or "SHIFT END FINALIZATION"
    elif is_model_change:
        h_slot = get_hour_slot(now)
        reason = "MODEL CHANGE OVERRIDE"
    else:
        end_hour = now.hour
        start_hour = (end_hour - 1) % 24
        h_slot = f"{start_hour}.00-{end_hour}.00"
        reason = "STANDARD HOURLY PUSH"

    rest_mins = round(hourly_rest_time / 60.0, 2)
    
    row_data = [
        current_shift["shift_id"], current_shift["date"], current_shift["model"], 
        h_slot, plan_output, hourly_output, current_shift["lot_number"], rest_mins
    ]

    print(f"\n[EVENT - HOURLY CALCULATION] Reason: {reason}")
    print(f" +--> Slot: {h_slot} | Base Mins: {base_minutes:.2f} | Lost Mins: {lost_minutes:.2f} | Available: {available_minutes:.2f}")
    print(f" +--> Target: {plan_output} | Actual: {hourly_output} | Hourly Rest: {rest_mins}m")
    print(f" +--> QUEUING DATA: {row_data}")
    
    # Publish the authoritative finalized row immediately for FlowFuse.
    hourly_event = {
        "shift_id": current_shift["shift_id"],
        "date": current_shift["date"],
        "line": current_shift["line"],
        "shift": current_shift["shift"],
        "model": current_shift["model"],
        "hour_slot": h_slot,
        "plan": plan_output,
        "actual": hourly_output,
        "lot_number": current_shift["lot_number"],
        "rest_time": rest_mins,
        "rest_time_unit": "minutes",
        "reason": reason,
        "finalized_at": datetime.now().astimezone().isoformat()
    }

    # Reset hourly trackers
    hourly_output = 0
    lost_time_this_hour = 0.0
    base_time_this_hour = 0.0
    hourly_rest_time = 0.0
    hourly_plan_state.update(planned_lost=0.0, segment_started_at=plan_segment_end.isoformat())
    if is_model_change:
        print("[EVENT] Model Change Flag triggered -> Resetting Total Output and Real Operating Time to 0.")
        total_output = 0 
        batch_run_time = 0.0      # Reset batch timer for the new model
        real_operating_time = 0.0 # Reset real operating time for the new model
    else:
        last_sent_hour = now.hour

    # The finalized values above and the reset state are committed together.
    # Therefore a restart cannot silently reset the hour without an outbox row.
    if hourly_event["shift_id"] != "NO PROD":
        checkpoint_and_queue_event(
            "hourly.finalized",
            hourly_event,
            shift_id=hourly_event["shift_id"],
        )
    else:
        checkpoint_runtime_state(force=True, reason="hourly reset without active shift")

    # Existing Google Sheets and MQTT destinations remain unchanged.
    google_sheets_queue.append({"tab": "Hourly_Data", "row": row_data})
    try:
        mqtt_client.publish(
            MQTT_TOPIC_LIVE_HOURLY,
            json.dumps(hourly_event),
            qos=1
        )
        print(f"[MQTT] Published finalized hourly row to '{MQTT_TOPIC_LIVE_HOURLY}'.")
    except Exception as e:
        print(f"[MQTT ERROR] Failed to publish finalized hourly row: {e}")

# ==========================================
# MQTT CALLBACKS
# ==========================================
def on_connect(client, userdata, flags, rc):
    client.subscribe([(MQTT_TOPIC_SHIFT_FORM, 0), (MQTT_TOPIC_SETUP, 0), 
                      (MQTT_TOPIC_NR_REJECT, 0), (MQTT_TOPIC_NR_DOWNTIME, 0), 
                      (MQTT_TOPIC_NR_ENDSHIFT, 0), (MQTT_TOPIC_MODE, 0),
                      (MQTT_TOPIC_PARAM_CONDITION, 0),
                      (MQTT_TOPIC_ADJUST_COUNT, 0), (MQTT_TOPIC_SHIFT_OVERRIDE, 0), ("nodered/downtime_session", 1),
                      (MQTT_TOPIC_REST_SCHEDULE, 1)]) # <--- ADDED SUBSCRIPTION HERE
    client.publish(
        MQTT_TOPIC_STATUS,
        json.dumps({
            "line_code": LINE_CODE,
            "status": "ONLINE",
            "recovered_from_sqlite": recovered_from_sqlite,
            "timestamp": datetime.now().astimezone().isoformat(),
        }),
        qos=1,
        retain=True,
    )
    print(f"\n[SYSTEM] Connected to MQTT Broker. Ready to receive commands.")


def apply_shift_form(data, navigate_to_hourly=True, shift_id_override=None, started_at=None):
    """Activate a validated form, preserving a matching late-entry buffer."""
    global current_shift
    expire_shift_entry_window()
    previous_shift_id = current_shift.get("shift_id", "NO PROD")
    date_clean = data.get("prodDate", "").replace("-", "")
    new_shift_id = shift_id_override or f"{date_clean}-{data.get('shift', '')}-{data.get('productionLine', '').replace(' ', '')}"
    if previous_shift_id != "NO PROD" and previous_shift_id != new_shift_id:
        print(
            "[SHIFT WARNING] A different shift is already active. "
            "The new form was rejected so active production counters are preserved."
        )
        return
    adopting_shift_buffer = (
        previous_shift_id == "NO PROD" and shift_entry_window_is_active()
    )
    current_shift["shift_id"] = new_shift_id
    current_shift["source_form"] = dict(data)
    current_shift["scheduled_start_at"] = (started_at or calculate_shift_start_datetime(
        data.get("prodDate"), data.get("shift"), data.get("overtime", False), data.get("workingTime")
    )).isoformat()

    def parse_ops(op_data):
        if isinstance(op_data, list): return ", ".join(op_data)
        return str(op_data) if op_data else "-"

    current_shift.update({
        "date": data.get("prodDate", "-"),
        "line": data.get("productionLine", "-"),
        "shift": data.get("shift", "-"),
        "group": data.get("group", "-"),
        "workingTime": data.get("workingTime", "-"),
        "overtime": coerce_bool(data.get("overtime", False)),
        "supervisor": data.get("supervisor", "-"),
        "leader": data.get("lineLeader", "-"),
        "forming": parse_ops(data.get("formingOperator")),
        "waterjet": parse_ops(data.get("waterjetOperator")),
        "assembly": parse_ops(data.get("assemblyOperator")),
        "quality": data.get("qualityOperator", "-")
    })
    try:
        scheduled_end = calculate_shift_end_datetime(
            current_shift["date"],
            current_shift["shift"],
            current_shift["overtime"],
            current_shift["workingTime"],
        )
        current_shift["scheduled_end_at"] = scheduled_end.isoformat()
        print(
            "[SCHEDULE] Shift will automatically end at "
            f"{scheduled_end.strftime('%Y-%m-%d %I:%M %p')}."
        )
    except ValueError as exc:
        current_shift["scheduled_end_at"] = None
        print(f"[SCHEDULE ERROR] Automatic shift end disabled: {exc}")

    if adopting_shift_buffer:
        clear_shift_entry_window()
        print(
            "[SHIFT BUFFER] Shift form accepted. Buffered production "
            f"was assigned to {current_shift['shift_id']} without resetting counters."
        )

    print(f"\n[MQTT EVENT] New Shift Started: {current_shift['shift_id']}")
    row_data = [
        current_shift["shift_id"], current_shift["date"], current_shift["line"],
        current_shift["shift"], current_shift["group"], current_shift["workingTime"],
        current_shift["supervisor"], current_shift["leader"],
        current_shift["forming"], current_shift["waterjet"],
        current_shift["assembly"], current_shift["quality"]
    ]
    print(f" +--> QUEUING SHIFT DATA: {row_data}")
    google_sheets_queue.append({"tab": "Shift_Data", "row": row_data})
    shift_event_type = (
        "shift.updated"
        if previous_shift_id == current_shift["shift_id"]
        else "shift.started"
    )
    checkpoint_and_queue_event(
        shift_event_type,
        {
            "line_code": LINE_CODE,
            "source_shift_id": current_shift["shift_id"],
            "shift": dict(current_shift),
            "source_payload": data,
        },
        event_id=data.get("event_id"),
    )
    publish_shift_form_result("active", data, navigate_to_hourly=navigate_to_hourly)
    return True


def publish_shift_form_result(status, data, message="", navigate_to_hourly=True):
    """Acknowledge forms so Node-RED only writes accepted production forms."""
    result = {"status": status, "source_payload": data, "message": message,
              "active_shift": dict(current_shift), "pending_shift": pending_shift_form,
              "navigate_to_hourly": navigate_to_hourly}
    try:
        mqtt_client.publish(f"{LINE_CODE.lower()}/shift_form_result", json.dumps(result), qos=1)
    except Exception as exc:
        print(f"[SHIFT ACK ERROR] {exc}")


def receive_shift_form(data, moment=None, navigate_to_hourly=True):
    global pending_shift_form, last_production_day
    moment = moment or datetime.now()
    with shift_state_lock:
        if coerce_bool(data.get("testMode", False)):
            print("[TEST] Preview ignored; production state is unchanged.")
            return False
        if data.get("action") == "resend_active":
            if current_shift.get("shift_id") == "NO PROD":
                publish_shift_form_result("rejected", data, "There is no active shift to resend.")
                return False
            source = current_shift.get("source_form")
            if not isinstance(source, dict):
                publish_shift_form_result("rejected", data, "Re-enter the active shift details once before using resend.")
                return False
            data = dict(source)
        try:
            start = calculate_shift_start_datetime(data.get("prodDate"), data.get("shift"),
                                                   data.get("overtime", False), data.get("workingTime"))
            end = calculate_shift_end_datetime(data.get("prodDate"), data.get("shift"),
                                               data.get("overtime", False), data.get("workingTime"))
        except (ValueError, TypeError) as exc:
            publish_shift_form_result("rejected", data, str(exc))
            return False
        if moment >= end:
            publish_shift_form_result("rejected", data, "This shift has already ended. Check the production date.")
            return False
        active_end = get_current_shift_end_datetime()
        new_id = f"{data.get('prodDate', '').replace('-', '')}-{data.get('shift', '')}-{data.get('productionLine', '').replace(' ', '')}"
        if moment < start:
            if active_end is not None and start < active_end:
                publish_shift_form_result("rejected", data, "Next shift overlaps the active shift. Check OT and working hours.")
                return False
            pending_shift_form = dict(data)
            checkpoint_runtime_state(force=True, reason="pending shift saved")
            publish_shift_form_result("pending", data, f"Waiting until {start.isoformat()}")
            return True
        if active_end is not None and moment >= active_end:
            execute_end_shift(hour_slot_override=hour_slot_for_shift_end(active_end),
                              end_reason="SCHEDULED SHIFT END")
            start_shift_entry_window(active_end)
        elif current_shift.get("shift_id") != "NO PROD" and current_shift.get("shift_id") != new_id:
            publish_shift_form_result("rejected", data, "Another shift is still active.")
            return False
        if production_day_key(moment) != last_production_day:
            force_production_day_reset(moment)
            last_production_day = production_day_key(moment)
        if current_shift.get("shift_id") == "NO PROD":
            buffered_start = parse_shift_entry_datetime(shift_entry_window_started_at)
            if buffered_start != start:
                reset_production_runtime_counters()
                clear_shift_entry_window()
                start_shift_entry_window(start)
        # Clear the pending copy before the activation checkpoint, for restart safety.
        if pending_shift_form is not None:
            pending_id = f"{pending_shift_form.get('prodDate', '').replace('-', '')}-{pending_shift_form.get('shift', '')}-{pending_shift_form.get('productionLine', '').replace(' ', '')}"
            if pending_id == new_id:
                pending_shift_form = None
        return apply_shift_form(data, navigate_to_hourly=navigate_to_hourly)


def next_override_shift_id(base_id, ending_id):
    """Give a restarted shift its own ID so Sheets rows, PDFs and checksheet records stay separate."""
    if ending_id != base_id and not ending_id.startswith(base_id + "-R"):
        return base_id
    suffix = ending_id[len(base_id) + 2:]
    return f"{base_id}-R{(int(suffix) if suffix.isdigit() else 1) + 1}"


def override_shift(data, moment=None):
    """Smart Checksheet override: end the active shift now and start this shift at once, from zero."""
    global pending_shift_form, last_production_day
    moment = moment or datetime.now()
    with shift_state_lock:
        reason = str(data.get("overrideReason") or "").strip()[:200]
        if not reason:
            publish_shift_form_result("rejected", data, "A reason is required to end and start a new shift.")
            return False
        try:
            start = calculate_shift_start_datetime(data.get("prodDate"), data.get("shift"),
                                                   data.get("overtime", False), data.get("workingTime"))
            end = calculate_shift_end_datetime(data.get("prodDate"), data.get("shift"),
                                               data.get("overtime", False), data.get("workingTime"))
        except (ValueError, TypeError) as exc:
            publish_shift_form_result("rejected", data, str(exc))
            return False
        if moment >= end:
            publish_shift_form_result("rejected", data, "This shift has already ended. Check the production date.")
            return False
        ending_id = current_shift.get("shift_id", "NO PROD")
        print(f"\n[MQTT EVENT] Shift override from Smart Checksheet by {data.get('overrideBy', '-')}: {reason}")
        if ending_id != "NO PROD":
            execute_end_shift(end_reason="OVERRIDE SHIFT END")
        # Start from zero: never adopt production buffered before the override.
        reset_production_runtime_counters()
        clear_shift_entry_window()
        if production_day_key(moment) != last_production_day:
            force_production_day_reset(moment)
            last_production_day = production_day_key(moment)
        pending_shift_form = None
        base_id = f"{data.get('prodDate', '').replace('-', '')}-{data.get('shift', '')}-{data.get('productionLine', '').replace(' ', '')}"
        return apply_shift_form(data, shift_id_override=next_override_shift_id(base_id, ending_id),
                                started_at=moment if moment < start else None)


def advance_shift_schedule(moment=None):
    """Finalize outgoing shifts, enforce 08:00, then activate due pending forms."""
    global last_production_day, pending_shift_form
    moment = moment or datetime.now()
    changed = False
    with shift_state_lock:
        scheduled_end = get_current_shift_end_datetime()
        if scheduled_end is not None and moment >= scheduled_end:
            print(f"[SYSTEM] Scheduled shift end reached: {scheduled_end.isoformat()}")
            execute_end_shift(hour_slot_override=hour_slot_for_shift_end(scheduled_end),
                              end_reason="SCHEDULED SHIFT END")
            start_shift_entry_window(scheduled_end)
            changed = True
        production_day = production_day_key(moment)
        if production_day != last_production_day:
            force_production_day_reset(moment)
            last_production_day = production_day
            changed = True
        if pending_shift_form is not None:
            form = dict(pending_shift_form)
            try:
                start = calculate_shift_start_datetime(form.get("prodDate"), form.get("shift"),
                                                       form.get("overtime", False), form.get("workingTime"))
                end = calculate_shift_end_datetime(form.get("prodDate"), form.get("shift"),
                                                   form.get("overtime", False), form.get("workingTime"))
                if moment >= end:
                    pending_shift_form = None
                    checkpoint_runtime_state(force=True, reason="expired pending shift discarded")
                    publish_shift_form_result("rejected", form, "Pending shift expired while offline.")
                elif moment >= start:
                    if not receive_shift_form(form, moment, navigate_to_hourly=False):
                        pending_shift_form = None
                        checkpoint_runtime_state(force=True, reason="conflicting pending shift discarded")
                    changed = True
            except (ValueError, TypeError) as exc:
                pending_shift_form = None
                checkpoint_runtime_state(force=True, reason="invalid pending shift discarded")
                publish_shift_form_result("rejected", form, str(exc))
    return changed


def record_downtime(data):
    global current_mode, force_delay
    print(f"\n[MQTT EVENT] Downtime Data Received")
    # Logged during rest: the line stays in rest (after_rest_mode() then gives Normal).
    if current_mode != MODE_NORMAL and not rest_state.get("active"):
        print(f"\n[STATE CHANGE] Downtime logged. Auto-reverting mode: {current_mode} -> {MODE_NORMAL}")
        current_mode = MODE_NORMAL
        force_delay = True # TRIGGER: Auto-skip loading on next product detection

    row_data = [
        current_shift["shift_id"], get_hour_slot(),
        data.get("category", ""), data.get("code", ""),
        data.get("durationMinutes", ""), data.get("description", ""), data.get("remarks", "")
    ]
    print(f" +--> QUEUING DOWNTIME: {row_data}")
    google_sheets_queue.append({"tab": "Downtime_Data", "row": row_data})
    if current_shift["shift_id"] != "NO PROD":
        checkpoint_and_queue_event(
            "downtime.recorded",
            {
                "shift_id": current_shift["shift_id"],
                "line_code": LINE_CODE,
                "hour_slot": get_hour_slot(),
                "category": data.get("category", ""),
                "code": data.get("code", ""),
                "duration_minutes": data.get("durationMinutes", ""),
                "description": data.get("description", ""),
                "remarks": data.get("remarks", ""),
                "action_taken": data.get("actionTaken", ""),
            },
            event_id=data.get("event_id"),
        )
    else:
        checkpoint_runtime_state(force=True, reason="downtime without active shift")


def process_downtime_command(command, automatic=False):
    global downtime_session, current_mode, force_delay
    with shift_state_lock:
        now_ms = int(time.time() * 1000)
        result = {"state": downtime_session, "server_ms": now_ms, "mode": current_mode,
                  "event": None, "log": None, "error": "", "command_id": command.get("command_id"),
                  "client": command.get("client")}
        try:
            if not automatic and rest_state.get("active") and command.get("action") == "start":
                raise ValueError("Rest time now. Start the timer after rest.")
            if not automatic and command.get("action") == "mode" and rest_schedule.holds_schedule(rest_schedule_data, current_shift.get("shift_id")):
                raise ValueError("Rest starts and ends by itself at the fixed rest times.")
            updated, effects = downtime_transition(downtime_session, command, now_ms,
                                                    current_shift.get("shift_id", "NO PROD"), automatic)
            # Model Change mode no longer closes the hourly row: the model/lot change itself does (close_segment_for_setup).
            downtime_session = updated
            # Stopped or logged during rest: the line stays in rest; after_rest_mode() decides what follows.
            if effects["mode"] is not None and not rest_state.get("active"):
                current_mode = effects["mode"]
                if current_mode == MODE_NORMAL:
                    force_delay = True
            if effects["log"] is not None:
                record_downtime(effects["log"])
            elif command.get("action") != "get":
                checkpoint_runtime_state(force=True, reason="shared downtime session")
            result.update(state=downtime_session)
            result.update(effects)
            result["mode_changed"] = effects["mode"] is not None
            # Null effect means preserve actual mode in the state reply.
            result["mode"] = current_mode
        except (ValueError, TypeError) as exc:
            result["error"] = str(exc)
        try:
            mqtt_client.publish(f"{LINE_CODE.lower()}/downtime_result", json.dumps(result), qos=1)
        except Exception as exc:
            print(f"[DOWNTIME ACK ERROR] {exc}")
        return result


def after_rest_mode():
    if current_shift.get("shift_id") != "NO PROD" and downtime_session.get("status") == "running":
        return derived_mode(downtime_session.get("data") or {})
    return MODE_NORMAL


def apply_rest_schedule(now_ms=None):
    """Start or end fixed rest by the clock. A running downtime timer pauses for the rest and goes on after it."""
    global rest_state, current_mode, downtime_session, force_delay
    with shift_state_lock:
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        rest_state, change = rest_schedule.rest_step(rest_state, rest_schedule_data, current_shift.get("shift_id", "NO PROD"), now_ms)
        if change == "start":
            downtime_session = pause_downtime(downtime_session, now_ms)
            print(f"\n[REST] Fixed rest started: {current_mode} -> {MODE_REST} until {datetime.fromtimestamp(rest_state['end_ms'] / 1000).strftime('%H:%M')}")
            current_mode = MODE_REST
            checkpoint_runtime_state(force=True, reason="fixed rest started")
        elif change == "end":
            # Back to the timer's own mode (Down, Planned Stop, Model Change) while it still runs, else Normal.
            current_mode = after_rest_mode()
            if downtime_session.get("status") == "running":
                downtime_session = resume_downtime(downtime_session, now_ms)
            if current_mode == MODE_NORMAL:
                force_delay = True
            print(f"\n[REST] Fixed rest ended: back to {current_mode}")
            checkpoint_runtime_state(force=True, reason="fixed rest ended")


def receive_rest_schedule(data):
    global rest_schedule_data
    try:
        parsed = rest_schedule.parse_schedule(data, LINE_CODE)
    except ValueError as exc:
        print(f"[REST] Schedule ignored: {exc}")
        return False
    with shift_state_lock:
        if rest_schedule_data != parsed:
            rest_schedule_data = parsed
            print(f"[REST] Schedule {parsed['schedule_id']} for {parsed['shift_id']}: " + ", ".join(
                f"{datetime.fromtimestamp(a / 1000).strftime('%H:%M')}-{datetime.fromtimestamp(b / 1000).strftime('%H:%M')}" for a, b in parsed["windows"]))
            checkpoint_runtime_state(force=True, reason="rest schedule")
    return True


def finish_due_downtime():
    with shift_state_lock:
        if downtime_session.get("status") == "running" and downtime_session.get("paused_at") is None and downtime_session.get("target_ms") is not None:
            if time.time() * 1000 >= downtime_session["target_ms"]:
                process_downtime_command({"action": "expire"}, automatic=True)

def on_message(client, userdata, msg):
    global current_mode, current_shift, total_rejects, force_delay
    global hourly_output, total_output, shift_total_output, current_cycle_time
    
    topic = msg.topic
    
    try:
        payload_str = msg.payload.decode('utf-8').strip()
        try: data = json.loads(payload_str); is_json = True
        except ValueError: data = payload_str; is_json = False

        if is_json and isinstance(data, dict) and coerce_bool(data.get("testMode", False)):
            print("[TEST] Command ignored; production state is unchanged.")
            return

        if topic == "nodered/downtime_session" and is_json:
            process_downtime_command(data)

        elif topic == MQTT_TOPIC_SHIFT_FORM and is_json:
            receive_shift_form(data)

        elif topic == MQTT_TOPIC_SHIFT_OVERRIDE and is_json:
            override_shift(data)

        elif topic == MQTT_TOPIC_SETUP and is_json:
            close_segment_for_setup(data)
            print(f"\n[MQTT EVENT] Setup / Model Target Updated")
            if "model" in data: current_shift["model"] = data.get("model", "-")
            if "lot_number" in data: current_shift["lot_number"] = data.get("lot_number", "-")
            if "hourly_plan" in data:
                current_shift["target"] = data.get("hourly_plan", 0)
            elif "total_target" in data:
                current_shift["target"] = data.get("total_target", 0)
            if "standard_cycle" in data: current_shift["standard_cycle"] = float(data.get("standard_cycle", 1.0))
            print(f" +--> Current Model: {current_shift['model']} | Lot: {current_shift['lot_number']} | Cycle: {current_shift['standard_cycle']}")
            if current_shift["shift_id"] != "NO PROD":
                checkpoint_and_queue_event(
                    "model.configured",
                    {
                        "shift_id": current_shift["shift_id"],
                        "line_code": LINE_CODE,
                        "model": current_shift["model"],
                        "lot_number": current_shift["lot_number"],
                        "target": current_shift["target"],
                        "standard_cycle": current_shift["standard_cycle"],
                        "source_payload": data,
                    },
                    event_id=data.get("event_id"),
                )
            else:
                checkpoint_runtime_state(force=True, reason="model setup without active shift")

        elif topic == MQTT_TOPIC_NR_REJECT and is_json:
            print(f"\n[MQTT EVENT] Reject Data Received")
            
            # 1. LIVE DASHBOARD CALCULATION: 
            new_dashboard_rejects = safe_int(data.get("totalRejectNG"))
            total_rejects += new_dashboard_rejects

            # 2. GOOGLE SHEETS (CHECKSHEET) DATA:
            row_data = [
                current_shift["shift_id"], get_hour_slot(), 
                data.get("totalSlabReject", ""), data.get("slabRejectCode", ""), 
                data.get("totalReturnRoll", ""), data.get("ohtNumber", ""), 
                data.get("totalRejectNG", ""), data.get("ngRejectCode", ""), 
                data.get("totalLoftLayerReject", ""), data.get("loftLayerRejectCode", "")
            ]
            print(f" +--> QUEUING REJECT: {row_data} | Running Total Rejects (Dashboard): {total_rejects}")
            google_sheets_queue.append({"tab": "Reject_Data", "row": row_data})
            if current_shift["shift_id"] != "NO PROD":
                checkpoint_and_queue_event(
                    "reject.recorded",
                    {
                        "shift_id": current_shift["shift_id"],
                        "line_code": LINE_CODE,
                        "hour_slot": get_hour_slot(),
                        "slab_quantity": data.get("totalSlabReject", ""),
                        "slab_code": data.get("slabRejectCode", ""),
                        "return_roll_quantity": data.get("totalReturnRoll", ""),
                        "oht_number": data.get("ohtNumber", ""),
                        "ng_quantity": data.get("totalRejectNG", ""),
                        "ng_code": data.get("ngRejectCode", ""),
                        "loft_quantity": data.get("totalLoftLayerReject", ""),
                        "loft_code": data.get("loftLayerRejectCode", ""),
                    },
                    event_id=data.get("event_id"),
                )
            else:
                checkpoint_runtime_state(force=True, reason="reject without active shift")

        elif topic == MQTT_TOPIC_NR_DOWNTIME and is_json:
            record_downtime(data)

        elif topic == MQTT_TOPIC_NR_ENDSHIFT:
            if isinstance(data, dict):
                is_end = data.get("value", False)
            else:
                is_end = data
                
            if is_end == True or str(is_end).lower() == "true":
                print(f"\n[MQTT EVENT] End Shift Requested from Node-RED!")
                reset_time = datetime.now()
                execute_end_shift()
                start_shift_entry_window(reset_time)

        elif topic == MQTT_TOPIC_PARAM_CONDITION and is_json:
            print(f"\n[MQTT EVENT] Parameter Condition Data Received")
            
            param_data = data.get("paramData", [{}])[0] if data.get("paramData") else {}
            temp_data = data.get("tempData", [{}])[0] if data.get("tempData") else {}
            glue_data = data.get("glueData", [{}])[0] if data.get("glueData") else {}
            
            model = param_data.get("model") or current_shift["model"]
            
            row_data = [
                current_shift["shift_id"], 
                model,
                param_data.get("heating", ""), 
                param_data.get("cooling", ""), 
                param_data.get("shuttle", ""), 
                param_data.get("waterjet", ""),
                temp_data.get("rh", ""), 
                temp_data.get("ctr", ""), 
                temp_data.get("lh", ""),
                glue_data.get("std", ""), 
                glue_data.get("act", "")
            ]
            
            print(f" +--> QUEUING PARAMETER DATA: {row_data}")
            google_sheets_queue.append({"tab": "Parameter_Data", "row": row_data})
            if current_shift["shift_id"] != "NO PROD":
                checkpoint_and_queue_event(
                    "parameter.recorded",
                    {
                        "shift_id": current_shift["shift_id"],
                        "line_code": LINE_CODE,
                        "model": model,
                        "heating": param_data.get("heating", ""),
                        "cooling": param_data.get("cooling", ""),
                        "shuttle": param_data.get("shuttle", ""),
                        "waterjet": param_data.get("waterjet", ""),
                        "rh": temp_data.get("rh", ""),
                        "ctr": temp_data.get("ctr", ""),
                        "lh": temp_data.get("lh", ""),
                        "glue_standard": glue_data.get("std", ""),
                        "glue_actual": glue_data.get("act", ""),
                    },
                    event_id=data.get("event_id"),
                )
            else:
                checkpoint_runtime_state(force=True, reason="parameters without active shift")

        elif topic == MQTT_TOPIC_REST_SCHEDULE and is_json:
            receive_rest_schedule(data)

        elif topic == MQTT_TOPIC_MODE:
            if rest_state.get("active") or rest_schedule.holds_schedule(rest_schedule_data, current_shift.get("shift_id")) and str(data).upper() in (MODE_REST, MODE_NORMAL):
                print("[MODE WARNING] Rest is automatic at the fixed rest times; mode command ignored.")
                return
            if downtime_session.get("status") == "running":
                print("[MODE WARNING] Stop the shared downtime timer before changing mode.")
                return
            new_mode = str(data).upper()
            valid_modes = [MODE_NORMAL, MODE_DOWN, MODE_MODEL_CHANGE, MODE_REST, MODE_PLANNED_STOP]
            if new_mode in valid_modes:
                # Model Change mode no longer closes the hourly row: the model/lot change itself does (close_segment_for_setup).
                
                if current_mode != new_mode:
                    print(f"\n[STATE CHANGE] Machine Mode changed: {current_mode} -> {new_mode}")
                    
                    # --- NEW TRIGGER ---
                    # If returning to NORMAL from REST (or any other mode), arm the force_delay flag
                    if new_mode == MODE_NORMAL:
                        print("[EVENT] Returning to NORMAL mode. Next product detection will jump straight to DELAY.")
                        force_delay = True
                        
                    current_mode = new_mode
                    checkpoint_runtime_state(force=True, reason="machine mode change")

        # ==========================================
        # NEW BLOCK: ADJUST PRODUCT COUNT (+1 / -1)
        # ==========================================
        elif topic == MQTT_TOPIC_ADJUST_COUNT and is_json:
            adjust_val = safe_int(data.get("adjust", 0))
            print(f"\n[MQTT EVENT] Manual Count Adjustment Received: {adjust_val}")
            
            # Apply adjustment and ensure counts never go below 0
            hourly_output = max(0, hourly_output + adjust_val)
            total_output = max(0, total_output + adjust_val)
            shift_total_output = max(0, shift_total_output + adjust_val)
            current_cycle_time = (
                (real_operating_time / total_output) / 60.0
                if total_output > 0 else 0.0
            )
            
            print(f" +--> Corrected Counts -> Hourly: {hourly_output} | Total: {total_output} | Shift: {shift_total_output}")
            if current_shift["shift_id"] != "NO PROD":
                checkpoint_and_queue_event(
                    "count.adjusted",
                    {
                        "shift_id": current_shift["shift_id"],
                        "line_code": LINE_CODE,
                        "adjustment": adjust_val,
                        "hourly_output_after": hourly_output,
                        "model_output_after": total_output,
                        "shift_output_after": shift_total_output,
                        "reason": data.get("reason", ""),
                        "operator": data.get("operator", ""),
                    },
                    event_id=data.get("event_id"),
                )
            else:
                checkpoint_runtime_state(force=True, reason="count adjustment without active shift")

    except Exception as e: 
        print(f"\n[ERROR] MQTT parsing failed: {e} | Payload: {msg.payload}")

restore_runtime_state()
reset_stale_shift_after_startup()

mqtt_client = mqtt.Client()
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message 
mqtt_client.will_set(
    MQTT_TOPIC_STATUS,
    json.dumps({"line_code": LINE_CODE, "status": "OFFLINE"}),
    qos=1,
    retain=True,
)
mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)
mqtt_client.loop_start()
if outbox_sender is not None:
    outbox_sender.start()
if outbox_sender is not None and outbox_sender.enabled:
    print(f"[OUTBOX] Background API sender enabled: {TRUSTED_API_EVENTS_URL}")
elif persistence_store is not None:
    print("[OUTBOX] API sender disabled; events will remain safely PENDING in SQLite.")
else:
    print("[OUTBOX] Disabled because SQLite persistence is unavailable.")

# ==========================================
# MAIN EXECUTION LOOP
# ==========================================
def process_gsheets_queue():
    if len(google_sheets_queue) > 0:
        item = google_sheets_queue.pop(0)
        action = item.get("action", "APPEND_ROW")
        if action == "GENERATE_PDF":
            payload = {
                "action": "GENERATE_PDF",
                "shift_id": item["shift_id"],
            }
            description = f"PDF generation for {item['shift_id']}"
        else:
            payload = {
                "action": "APPEND_ROW",
                "tab_name": item["tab"],
                "row_data": item["row"],
            }
            description = f"{item['tab']} data"

        print(f"\n[HTTP] Attempting Google action: {description}...")
        try:
            response = requests.post(WEB_APP_URL, json=payload, timeout=15)
            response.raise_for_status()
            try:
                response_body = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"Apps Script returned non-JSON response: {response.text[:200]}"
                ) from exc

            if response_body.get("status") != "success":
                raise RuntimeError(
                    f"Apps Script rejected the request: {response_body}"
                )

            print(f"[HTTP] SUCCESS! Completed Google action: {description}.")
        except Exception as e: 
            print(f"[HTTP ERROR] Failed to send. Re-queuing action. Error: {e}")
            google_sheets_queue.insert(0, item)

def publish_live_data():
    global last_live_snapshot_publish

    # Same available-time formula used by push_hourly_to_sheets().
    standard_cycle = current_shift.get("standard_cycle", 1.0)
    live_base_minutes = base_time_this_hour / 60.0
    live_lost_minutes = lost_time_this_hour / 60.0
    live_available_minutes = max(0.0, live_base_minutes - live_lost_minutes)
    live_plan = (
        int(live_available_minutes / standard_cycle)
        if standard_cycle > 0 else 0
    )
    full_hour_plan = int(60.0 / standard_cycle) if standard_cycle > 0 else 0
    # The plan shown on the tablet is fixed for the hour (planned stops only lower it), not the minutes so far.
    live_plan = current_segment_plan()[0]

    payload = {
        "shift_id": current_shift["shift_id"],
        "line_code": LINE_CODE,
        "hour_slot": get_hour_slot(),
        "line": current_shift["line"],
        "date": current_shift["date"],
        "shift": current_shift["shift"],
        "group": current_shift["group"],
        "working_time": current_shift["workingTime"],
        "overtime": current_shift.get("overtime", False),
        "scheduled_end_at": current_shift.get("scheduled_end_at"),
        "scheduled_start_at": current_shift.get("scheduled_start_at"),
        "pending_shift": pending_shift_form,
        "downtime_session": downtime_session,
        "rest_schedule_id": rest_schedule_data.get("schedule_id") if rest_schedule.holds_schedule(rest_schedule_data, current_shift["shift_id"]) else None,
        "rest_active": bool(rest_state.get("active")),
        "rest_end_ms": rest_state.get("end_ms"),
        "rest_resume_mode": after_rest_mode() if rest_state.get("active") else None,
        "server_ms": int(time.time() * 1000),
        "persistence_enabled": persistence_store is not None,
        "supervisor": current_shift["supervisor"],
        "leader": current_shift["leader"],
        "forming_operator": current_shift["forming"],
        "waterjet_operator": current_shift["waterjet"],
        "assembly_operator": current_shift["assembly"],
        "quality_inspector": current_shift["quality"],
        "model": current_shift["model"],
        "lot_number": current_shift["lot_number"],
        "hourly_plan": current_shift.get("target", 0),
        "machine_status": current_status,
        "current_mode": current_mode,
        
        # New Output metrics
        "product_count": total_output,                     # Resets on model change
        "total_product_count": shift_total_output,         # Resets on shift end
        "hourly_output": hourly_output,
        "live_plan": live_plan,
        "full_hour_plan": full_hour_plan,
        "hour_base_minutes": round(live_base_minutes, 2),
        "hour_lost_minutes": round(live_lost_minutes, 2),
        "hour_available_minutes": round(live_available_minutes, 2),
        "total_reject": total_rejects,                     # Dashboard Rejects Only
        "recovered_from_sqlite": recovered_from_sqlite,
        "shift_entry_status": (
            "WAITING_FOR_SHIFT" if shift_entry_window_is_active() else
            ("ACTIVE" if current_shift["shift_id"] != "NO PROD" else "NO_PROD")
        ),
        "shift_entry_window_ends_at": shift_entry_window_ends_at,
        
        # Cycle metrics
        "current_cycle_time": round(current_cycle_time, 2), 
        "standard_cycle_time": current_shift.get("standard_cycle", 1.0),
        
        # Timing Metrics
        "real_operating_time": round(real_operating_time, 2), 
        "total_real_operating_time": round(total_real_operating_time, 2),
        "run_time": round(run_time, 2),
        "loading_time": round(loading_time, 2),
        "delay_time": round(delay_time, 2),
        "downtime": round(downtime, 2),
        "total_rest_time": round(total_rest_time, 2),
        "hourly_rest_time": round(hourly_rest_time, 2),
        "planned_stop_time": round(planned_stop_time, 2),
        "model_change_time": round(model_change_time, 2),
        "total_machine_time": round(total_machine_time, 2)
    }
    try:
        mqtt_client.publish(MQTT_TOPIC_DATA, json.dumps(payload))

        now = time.time()
        if now - last_live_snapshot_publish >= 1.0:
            mqtt_client.publish(
                MQTT_TOPIC_LIVE_SNAPSHOT,
                json.dumps(payload),
                qos=1,
                retain=True
            )
            last_live_snapshot_publish = now
    except Exception as e:
        print(f"[MQTT ERROR] Failed to publish live data: {e}")
    return payload

print("=====================================================")
print("  PRS Production Tracker Started (Verbose Debug Mode)")
print("=====================================================")

last_loop_time = time.time()
last_debug_print_time = time.time()

try:
    while True:
        current_time = time.time()
        loop_delta = current_time - last_loop_time
        last_loop_time = current_time
        
        now = datetime.now()

        # A form that never arrives must not leave temporary production in the
        # official counters after the grace window.
        expire_shift_entry_window(now)

        # Python owns both end and start boundaries, including pending forms.
        if advance_shift_schedule(now):
            continue

        finish_due_downtime()
        apply_rest_schedule()

        # 1.6 Check for Standard Hourly Push (at minute 00)
        if (
            current_shift["shift_id"] != "NO PROD"
            and now.minute == 0
            and now.hour != last_sent_hour
        ):
            push_hourly_to_sheets(is_model_change=False)

        # 2. Process Data Queue
        process_gsheets_queue()

        # 3. State & Timer Logic. Idle time between shifts must never become
        # first-hour production capacity.
        active_shift = current_shift.get("shift_id") != "NO PROD"
        buffering_shift_entry = shift_entry_window_is_active(now)
        production_tracking_enabled = active_shift or buffering_shift_entry
        production_loop_delta = loop_delta if production_tracking_enabled else 0.0
        base_time_this_hour += production_loop_delta
        total_machine_time += production_loop_delta
        
        # Only increment real operating time in NORMAL or DOWN modes
        if current_mode in (MODE_REST, MODE_PLANNED_STOP, MODE_MODEL_CHANGE):
            hourly_plan_state["planned_lost"] += production_loop_delta
        if current_mode in [MODE_NORMAL, MODE_DOWN]:
            real_operating_time += production_loop_delta
            total_real_operating_time += production_loop_delta

        # Fixed rest: pieces made during REST still count (operating, loading and delay time stay frozen).
        if current_mode in (MODE_NORMAL, MODE_REST):
            # ---> NEW: Accumulate time for the batch average
            if current_mode == MODE_NORMAL:
                batch_run_time += production_loop_delta
            
            # Non-blocking 2-second sensor stabilization.
            instant_state = 0 if GPIO.input(SENSOR_PIN) == 1 else 1

            if instant_state != raw_sensor_state:
                raw_sensor_state = instant_state
                sensor_state_change_time = current_time

            if (current_time - sensor_state_change_time) >= STABILIZATION_TIME:
                stable_sensor_state = raw_sensor_state

            current_raw_state = stable_sensor_state

            if current_raw_state == 1: # BLOCKED
                if not sensor_blocked and production_tracking_enabled:
                    hourly_output += 1
                    total_output += 1
                    shift_total_output += 1
                    
                    # Calculate cycle time in minutes
                    if total_output > 0:
                        current_cycle_time = (real_operating_time / total_output) / 60.0

                    sensor_blocked = True
                    blockage_start_time = current_time
                    # Product counts are critical, so do not wait for the normal
                    # five-second timer checkpoint.
                    checkpoint_runtime_state(force=True, reason="product detection")
                    print(f"\n[SENSOR] Product Detected! Hourly: {hourly_output} | Total (Model): {total_output} | Total (Shift): {shift_total_output} | Avg Cycle: {current_cycle_time:.2f}m")
                
                # --- APPLY FORCE DELAY FLAG ---
                if force_delay and current_mode == MODE_NORMAL:
                    blockage_start_time = current_time - 95  # Backdate it so it's instantly > 90s
                    force_delay = False
                # ------------------------------
                
                duration = current_time - blockage_start_time
                if current_mode == MODE_NORMAL:
                    if duration < 90:
                        current_status = STATUS_LOADING
                        loading_time += production_loop_delta
                    else:
                        current_status = STATUS_DELAY
                        delay_time += production_loop_delta

            else: # UNBLOCKED
                sensor_blocked = False
                if current_mode == MODE_NORMAL:
                    current_status = STATUS_RUN
                    run_time += production_loop_delta

        if current_mode != MODE_NORMAL:
            # Handle non-normal modes
            if current_mode == MODE_DOWN:
                current_status = STATUS_DOWN
                downtime += production_loop_delta
                lost_time_this_hour += production_loop_delta
            elif current_mode == MODE_REST:
                current_status = STATUS_REST
                total_rest_time += production_loop_delta
                hourly_rest_time += production_loop_delta
                lost_time_this_hour += production_loop_delta
            elif current_mode == MODE_PLANNED_STOP:
                current_status = STATUS_PLANNED_STOP
                planned_stop_time += production_loop_delta
                lost_time_this_hour += production_loop_delta
            elif current_mode == MODE_MODEL_CHANGE:
                current_status = STATUS_MODEL_CHANGE
                model_change_time += production_loop_delta
                lost_time_this_hour += production_loop_delta

        if buffering_shift_entry:
            current_status = STATUS_WAITING_FOR_SHIFT

        # Check for Status Changes to print in Terminal
        if current_status != previous_status:
            status_names = {0: "RUN", 1: "LOADING", 2: "DELAY", 3: "REST", 4: "DOWN", 5: "PLANNED STOP", 6: "MODEL CHANGE", 7: "WAITING FOR SHIFT"}
            print(f"\n[STATE CHANGE] Sensor/Machine Status changed: {status_names.get(previous_status)} -> {status_names.get(current_status)}")
            previous_status = current_status

        # Timer values change continuously. Saving every five seconds limits
        # timer loss without writing to the SD card on every 50 ms loop.
        checkpoint_runtime_state(reason="timer checkpoint")

        # 4. Publish Live Data & Verbose Terminal Print
        live_payload = publish_live_data()
        
        # Print a clean debug summary every 3 seconds so it doesn't flood the terminal instantly
        if current_time - last_debug_print_time >= 3.0:
            print(f"\n--- [LIVE TELEMETRY @ {datetime.now().strftime('%H:%M:%S')}] ---")
            print(f"Mode: {current_mode} | Status Code: {current_status}")
            print(f"Output -> Hourly: {hourly_output} | Model Total: {total_output} | Shift Total: {shift_total_output}")
            print(f"Cycles -> Current: {current_cycle_time:.2f}m | Standard: {current_shift.get('standard_cycle', 1.0)}m | Rejects: {total_rejects}")
            print(f"Timers -> Real Op Time: {real_operating_time:.1f}s | Total Real Op Time: {total_real_operating_time:.1f}s | Run: {run_time:.1f}s | Down: {downtime:.1f}s")
            print("---------------------------------------")
            last_debug_print_time = current_time
            
        time.sleep(0.05)

except KeyboardInterrupt: 
    print("\n\n[SYSTEM] Keyboard Interrupt Detected. Shutting down gracefully...")
finally: 
    checkpoint_runtime_state(force=True, reason="graceful shutdown")
    try:
        mqtt_client.publish(
            MQTT_TOPIC_STATUS,
            json.dumps({
                "line_code": LINE_CODE,
                "status": "OFFLINE",
                "timestamp": datetime.now().astimezone().isoformat(),
            }),
            qos=1,
            retain=True,
        )
    except Exception as e:
        print(f"[MQTT ERROR] Failed to publish shutdown status: {e}")
    if outbox_sender is not None:
        outbox_sender.stop()
        if outbox_sender.is_alive():
            outbox_sender.join(timeout=6.0)
    GPIO.cleanup()
    mqtt_client.disconnect()
    mqtt_client.loop_stop()
    if persistence_store is not None:
        persistence_store.close()
    print("[SYSTEM] Exit complete.")
