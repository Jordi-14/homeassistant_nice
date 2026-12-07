"""Received diagnostics remain available without asserting fresh physical faults."""

import json

from custom_components.nice_bidiwifi.diagnostic_reports import (
    MAX_REPORT_SNAPSHOTS,
    DiagnosticReports,
)
from custom_components.nice_bidiwifi.observations import ObservationStore
from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml
from custom_components.nice_bidiwifi.protocol.nhk.events import parse_nhk_event_frame
from tests.conftest import FakeClient, make_status
from tests.test_coordinator import _coordinator
from tests.test_events import _t4_event


def _diagnostic(*, event_id=17, timestamp="2026-12-05T13:28:30", cause="causeCodeX91"):
    return frame_xml(
        f'<Event id="{event_id}" type="DIAGNOSTIC"><Timestamp>{timestamp}</Timestamp>'
        '<Devices><Device id="1"><Properties><DoorStatus>closed</DoorStatus>'
        '<EventDetails>' + f'<CauseCode>{cause}</CauseCode>' +
        '<BasicDiagnostic>basicDiagCode00</BasicDiagnostic>'
        '<AdvDiagnostic>advDiagCode0000</AdvDiagnostic></EventDetails>'
        '</Properties></Device></Devices></Event>'
    )


async def test_retained_diagnostic_after_recovery_is_not_a_new_abnormal_stop(hass):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    owner.async_set_updated_data(make_status(state="opening", position=100, current_position=2374))
    owner.observations.seed(owner.data)
    controller = owner.event_controller
    controller.ensure_registered()
    try:
        controller._handle_raw_frame(_diagnostic())
        assert controller.abnormal_stop_count == 0
        assert owner.data.state == "opening"
        assert controller.diagnostic_reports.diagnostics()["last_report"]["reported_door_status"] == "closed"
        controller.mark_reconnecting()
        controller._handle_raw_frame(_diagnostic(event_id=18))
        reports = controller.diagnostic_reports.diagnostics()
        assert reports["received_count"] == 2
        assert reports["last_report"]["observation"] == "session_baseline"
        assert reports["last_report"]["same_report_seen_before"] is True
        assert reports["last_report"]["intervention_freshness"] == "unknown"
        assert controller.abnormal_stop_count == 0
        controller._handle_raw_frame(_t4_event("04 02 91 00 00 00"))
        assert controller.abnormal_stop_count == 1
    finally:
        await owner.async_shutdown()


async def test_pinned_diagnostic_survives_rolling_timeline_and_new_position(hass):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    owner.async_set_updated_data(make_status(state="opening", current_position=2374, position=100))
    owner.observations.apply_update(
        {"state": "opening", "current_position": 2374, "position": 100}, {}, source="dmp_get"
    )
    owner.event_controller.ensure_registered()
    try:
        owner.event_controller._handle_raw_frame(_diagnostic())
        for i in range(300):
            owner.incidents.add("measurement", "poll", {"encoder": i})
        owner.observations.apply_update({"current_position": 0}, {}, source="dmp_get")
        report = owner.event_controller.diagnostic_reports.diagnostics()["last_report"]
        assert report["raw_codes"]["cause_code"] == "causeCodeX91"
        assert report["position_before_event"]["current_position"]["value"] == 2374
        assert report["position_before_event"]["current_position"]["controller_value_freshness"] == "unverified"
        assert len(owner.incidents.records) == 256
    finally:
        await owner.async_shutdown()


def test_diagnostic_reports_bound_deduplicate_and_redact_snapshots():
    secret = "private-configured-device-password"
    reports = DiagnosticReports({"password": secret}, clock=lambda: 20)
    observations = ObservationStore(clock=lambda: 10)
    observations.apply_update({"current_position": 42}, {}, source="dmp_get")
    for event_id in range(3):
        event = parse_nhk_event_frame(_diagnostic(event_id=event_id, cause=secret))[0]
        reports.record(event, session=1, observations=observations)
    result = reports.diagnostics()
    assert result["received_count"] == 3
    assert len(result["snapshots"]) == 1
    assert result["last_report"]["repeat_count"] == 2
    assert result["last_report"]["position_before_event"]["current_position"]["read_age_seconds"] == 10
    assert secret not in json.dumps(result)
    result["snapshots"][0]["raw_codes"]["cause_code"] = "edited"
    assert reports.diagnostics()["last_report"]["raw_codes"]["cause_code"] != "edited"
    for i in range(20):
        event = parse_nhk_event_frame(_diagnostic(timestamp=str(i)))[0]
        reports.record(event, session=1, observations=observations)
    assert len(reports.diagnostics()["snapshots"]) == MAX_REPORT_SNAPSHOTS


async def test_same_code_in_a_later_observed_move_gets_its_own_snapshot(hass):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    owner.event_controller.ensure_registered()
    try:
        for state in ["opening", "stopped", "opening"]:
            owner.event_controller._handle_raw_frame(frame_xml(
                '<Event type="CHANGE"><Devices><Device id="1"><Properties>'
                f'<DoorStatus>{state}</DoorStatus></Properties></Device></Devices></Event>'
            ))
            if state == "opening":
                owner.event_controller._handle_raw_frame(_diagnostic())
        reports = owner.event_controller.diagnostic_reports.diagnostics()
        assert len(reports["snapshots"]) == 2
        assert reports["last_report"]["last_observation"] == "changed_movement_context"
        assert reports["last_report"]["intervention_freshness"] == "unknown"
    finally:
        await owner.async_shutdown()
