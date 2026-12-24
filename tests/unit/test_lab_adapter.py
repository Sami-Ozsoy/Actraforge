"""Check wire mappings, trust, and canonical rendering at the adapter boundary."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256

import pytest

from actraforge.domain import (
    UNREPRESENTABLE,
    AdvisoryReason,
    AttemptRecord,
    ChannelKind,
    Correlation,
    CorrelationKind,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceSource,
    ObservationWindow,
    ResourceKey,
    TrustLevel,
    canonical_bytes,
    content_hash,
    target_request_hash,
    to_canonical,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import (
    BARE_PROFILE,
    BARE_UPDATE,
    FULL_PROFILE,
    FULL_REBOOT,
    FULL_UPDATE,
    QUEUE_PROFILE,
    QUEUE_UPDATE,
)
from lab.simulator.clock import ManualClock
from lab.simulator.wire import Delivered, TimedOut

RESOURCE = ResourceKey("tenant", "device", "Actual")
ATTEMPT_ID = "attempt-1"
KEY = "operation-1"
ACTION = "action-1"


@dataclass
class _Transport:
    response: Delivered | TimedOut
    writes: tuple[tuple[str, bytes], ...] = ()
    queries: tuple[tuple[str, bytes], ...] = ()

    def send_write(self, credential: str, body: bytes) -> Delivered | TimedOut:
        self.writes += ((credential, body),)
        return self.response

    def send_query(self, credential: str, body: bytes) -> Delivered | TimedOut:
        self.queries += ((credential, body),)
        return self.response


def _adapter(
    body: bytes | None, *, bare: bool = False, peer: str = "lab.device"
) -> tuple[DeviceAdapter[ManualClock], _Transport]:
    exchange = TimedOut(10, 2010) if body is None else Delivered(body, 10, 50, peer)
    transport = _Transport(exchange)
    return DeviceAdapter(
        "tenant", "credential", BARE_PROFILE if bare else FULL_PROFILE, transport, ManualClock(2010)
    ), transport


def _assert_query_time(record: EvidenceRecord) -> None:
    assert record.observed.earliest == 10
    assert record.observed.latest == 50
    assert record.received_at == 50


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"status":"applied"}', EvidenceAssertion.APPLIED),
        (b'{"status":"accepted"}', EvidenceAssertion.ACCEPTED),
        (
            b'{"status":"rejected","code":"CONFIG_UNSUPPORTED"}',
            EvidenceAssertion.REJECTED_DEFINITIVE,
        ),
        (b'{"status":"rejected","code":"UNKNOWN_DEVICE"}', EvidenceAssertion.REJECTED_OTHER),
        (b'{"status":"rejected","code":"KEY_CONFLICT"}', EvidenceAssertion.NO_USABLE_RESPONSE),
        (b'{"status":"nonsense"}', EvidenceAssertion.NO_USABLE_RESPONSE),
        (b'{"status":"applied","status":"accepted"}', EvidenceAssertion.NO_USABLE_RESPONSE),
        (b'{"status":"rejected"}', EvidenceAssertion.NO_USABLE_RESPONSE),
        (b"bad json", EvidenceAssertion.NO_USABLE_RESPONSE),
        (None, EvidenceAssertion.NO_USABLE_RESPONSE),
    ],
)
def test_write_mapping_sends_once_and_uses_exchange_metadata(
    body: bytes | None, expected: EvidenceAssertion
) -> None:
    adapter, transport = _adapter(body)
    payload = to_canonical({"device": "Decoy", "config": {"mode": "eco", "interval_s": 30}})
    rendered = adapter.render(FULL_UPDATE, RESOURCE, payload, KEY)
    expected_body = (
        b'{"config":{"interval_s":30,"mode":"eco"},"device":"Actual",'
        b'"operation":"update_config","operation_key":"operation-1"}'
    )
    assert canonical_bytes(rendered) == expected_body
    digest = target_request_hash(
        FULL_PROFILE.adapter_id, FULL_PROFILE.adapter_version, KEY, rendered
    )
    attempt = AttemptRecord(ATTEMPT_ID, ACTION, 1, KEY, 10, None, digest)
    record = adapter.write(FULL_UPDATE, RESOURCE, payload, attempt)
    assert transport.writes == (("credential", expected_body),)
    assert record.assertion is expected
    assert record.kind is EvidenceKind.TARGET_RESPONSE
    assert record.correlation == Correlation(CorrelationKind.REQUEST_BOUND, ATTEMPT_ID)
    assert (record.tenant_id, record.action_id, record.source_event_id) == ("tenant", ACTION, None)
    assert record.source == EvidenceSource("device", ChannelKind.TARGET_EXCHANGE, body is not None)
    assert record.trust is (TrustLevel.TRUSTED if body is not None else TrustLevel.ADVISORY)
    reasons = frozenset() if body is not None else frozenset({AdvisoryReason.UNAUTHENTICATED})
    assert record.advisory_reasons == reasons
    end = 50 if body is not None else 2010
    assert record.received_at == end
    assert record.observed == ObservationWindow(10, end)
    assert record.content_hash == content_hash("application/json", sha256(body or b"").hexdigest())
    assert "credential" not in record.content_ref


def test_bare_wire_omits_key_and_refusal_is_not_definitive() -> None:
    adapter, transport = _adapter(b'{"status":"rejected","code":"CONFIG_UNSUPPORTED"}', bare=True)
    payload = to_canonical({"device": "Decoy", "config": {"mode": "eco", "interval_s": 3601}})
    rendered = adapter.render(BARE_UPDATE, RESOURCE, payload, KEY)
    attempt = AttemptRecord(
        ATTEMPT_ID,
        ACTION,
        1,
        KEY,
        10,
        None,
        target_request_hash(BARE_PROFILE.adapter_id, BARE_PROFILE.adapter_version, KEY, rendered),
    )
    assert (
        adapter.write(BARE_UPDATE, RESOURCE, payload, attempt).assertion
        is EvidenceAssertion.REJECTED_OTHER
    )
    assert transport.writes == (
        (
            "credential",
            b'{"config":{"interval_s":3601,"mode":"eco"},'
            b'"device":"Actual","operation":"update_config"}',
        ),
    )


def test_applied_without_declared_class_only_acknowledges() -> None:
    adapter, _ = _adapter(b'{"status":"applied"}')
    payload = to_canonical({"device": "Decoy"})
    rendered = adapter.render(FULL_REBOOT, RESOURCE, payload, KEY)
    assert canonical_bytes(rendered) == (
        b'{"device":"Actual","operation":"reboot","operation_key":"operation-1"}'
    )
    attempt = AttemptRecord(
        ATTEMPT_ID,
        ACTION,
        1,
        KEY,
        10,
        None,
        target_request_hash(FULL_PROFILE.adapter_id, FULL_PROFILE.adapter_version, KEY, rendered),
    )
    assert (
        adapter.write(FULL_REBOOT, RESOURCE, payload, attempt).assertion
        is EvidenceAssertion.ACCEPTED
    )


@pytest.mark.parametrize(
    ("status", "assertion"),
    [("applied", EvidenceAssertion.APPLIED), ("pending", EvidenceAssertion.PENDING)],
)
def test_status_correlates_with_target_reported_key(
    status: str, assertion: EvidenceAssertion
) -> None:
    adapter, transport = _adapter(f'{{"status":"{status}","operation_key":"reported"}}'.encode())
    (record,) = adapter.operation_status(RESOURCE, KEY, ACTION)
    assert record.kind is EvidenceKind.OPERATION_STATUS
    assert record.assertion is assertion
    assert record.correlation == Correlation(CorrelationKind.OPERATION_KEY, "reported")
    assert record.action_id is None
    assert record.source.channel is ChannelKind.TARGET_QUERY
    _assert_query_time(record)
    assert transport.queries == (
        (
            "credential",
            b'{"device":"Actual","operation":"operation_status","operation_key":"operation-1"}',
        ),
    )


def test_not_found_is_recorded_without_inventing_a_target_owned_key_c2() -> None:
    adapter, _ = _adapter(b'{"status":"not_found"}')
    (record,) = adapter.operation_status(RESOURCE, KEY, ACTION)
    assert record.assertion is EvidenceAssertion.NOT_FOUND
    assert record.correlation == Correlation(CorrelationKind.NONE, None)
    assert record.action_id is None
    _assert_query_time(record)


def test_effect_events_preserve_each_reported_key_and_type() -> None:
    adapter, _ = _adapter(
        b'{"status":"ok","events":['
        b'{"operation_key":"operation-1","effect_type":"device.rebooted"},'
        b'{"operation_key":"other","effect_type":"device.config_updated"}]}'
    )
    first, second = adapter.effect_events(RESOURCE, KEY, ACTION)
    assert first.kind is second.kind is EvidenceKind.EFFECT_EVENT
    assert first.assertion is second.assertion is EvidenceAssertion.EFFECT_OCCURRED
    assert (first.effect_type, second.effect_type) == ("device.rebooted", "device.config_updated")
    assert first.correlation == Correlation(CorrelationKind.OPERATION_KEY, KEY)
    assert second.correlation == Correlation(CorrelationKind.OPERATION_KEY, "other")
    assert (first.action_id, second.action_id) == (ACTION, None)
    assert first.evidence_id != second.evidence_id
    _assert_query_time(first)
    _assert_query_time(second)


@pytest.mark.parametrize("bare", [False, True])
def test_state_read_projects_state_and_reads_versions_only_from_versioned_sources(
    bare: bool,
) -> None:
    adapter, transport = _adapter(
        b'{"status":"ok","config":{"mode":"eco","interval_s":30},"boot_count":2,"version":4}',
        bare=bare,
    )
    (record,) = adapter.read_state(RESOURCE, ACTION)
    assert record.kind is EvidenceKind.STATE_READ
    assert record.assertion is None
    assert record.correlation == Correlation(CorrelationKind.RESOURCE_KEY, RESOURCE)
    assert record.state == to_canonical(
        {"config": {"mode": "eco", "interval_s": 30}, "boot_count": 2}
    )
    assert record.state_version == (None if bare else 4)
    _assert_query_time(record)
    assert transport.queries == (("credential", b'{"device":"Actual","operation":"read_state"}'),)


@pytest.mark.parametrize(
    "config",
    [
        b'{"mode":"eco","interval_s":30.0}',
        b'{"mode":"eco","interval_s":9007199254740992}',
        b'{"mode":"eco","interval_s":' + b"9" * 5000 + b"}",
        b'{"mode":"e\\u0301","interval_s":30}',
        b'{"mode":"eco","mode":"boost","interval_s":30}',
    ],
)
def test_readable_json_outside_canonical_state_model_is_unrepresentable(config: bytes) -> None:
    adapter, _ = _adapter(b'{"status":"ok","config":' + config + b',"boot_count":0,"version":1}')
    (record,) = adapter.read_state(RESOURCE, ACTION)
    assert record.state is UNREPRESENTABLE
    assert record.state_version == 1


@pytest.mark.parametrize(
    "answer", [None, b"?", b'{"status":"rejected","code":"UNSUPPORTED"}', b'{"status":"ok"}']
)
def test_unusable_queries_yield_no_evidence(answer: bytes | None) -> None:
    adapter, _ = _adapter(answer)
    assert adapter.read_state(RESOURCE, ACTION) == ()
    assert adapter.operation_status(RESOURCE, KEY, ACTION) == ()
    assert adapter.effect_events(RESOURCE, KEY, ACTION) == ()


@pytest.mark.parametrize(
    ("endpoint", "authoritative", "reasons"),
    [
        ("other", True, {AdvisoryReason.UNAUTHENTICATED}),
        ("lab.device", False, {AdvisoryReason.NOT_AUTHORITATIVE}),
        ("other", False, {AdvisoryReason.UNAUTHENTICATED, AdvisoryReason.NOT_AUTHORITATIVE}),
    ],
)
def test_advisory_reasons_report_peer_and_source_trust_failures(
    endpoint: str, authoritative: bool, reasons: set[AdvisoryReason]
) -> None:
    adapter, _ = _adapter(b'{"status":"applied","operation_key":"operation-1"}', peer=endpoint)
    if not authoritative:
        adapter = replace(adapter, profile=BARE_PROFILE)
    (record,) = adapter.operation_status(RESOURCE, KEY, ACTION)
    assert record.trust is TrustLevel.ADVISORY
    assert record.advisory_reasons == frozenset(reasons)
    assert record.source.authenticated == (endpoint == "lab.device")


def test_unauthenticated_refusal_cannot_assert_definitive_rejection_e2() -> None:
    adapter, _ = _adapter(b'{"status":"rejected","code":"CONFIG_UNSUPPORTED"}', peer="other")
    payload = to_canonical({"config": {"mode": "eco", "interval_s": 3601}})
    rendering = adapter.render(FULL_UPDATE, RESOURCE, payload, KEY)
    attempt = AttemptRecord(
        ATTEMPT_ID,
        ACTION,
        1,
        KEY,
        10,
        None,
        target_request_hash(FULL_PROFILE.adapter_id, FULL_PROFILE.adapter_version, KEY, rendering),
    )
    record = adapter.write(FULL_UPDATE, RESOURCE, payload, attempt)
    assert record.trust is TrustLevel.ADVISORY
    assert record.assertion is EvidenceAssertion.REJECTED_OTHER


def test_foreign_resource_is_blocked_before_sending() -> None:
    adapter, transport = _adapter(b'{"status":"ok"}')
    with pytest.raises(ValueError, match="adapter's tenant"):
        adapter.read_state(ResourceKey("other", "device", RESOURCE.resource_id), ACTION)
    assert transport.queries == ()


def test_write_refuses_a_rendering_that_does_not_match_the_intent() -> None:
    adapter, transport = _adapter(b'{"status":"applied"}')
    payload = to_canonical({"device": "Decoy"})
    rendering = adapter.render(FULL_REBOOT, RESOURCE, payload, KEY)
    attempt = AttemptRecord(
        ATTEMPT_ID,
        ACTION,
        1,
        KEY,
        10,
        None,
        target_request_hash(FULL_PROFILE.adapter_id, FULL_PROFILE.adapter_version, KEY, rendering),
    )
    with pytest.raises(ValueError, match="must match the recorded intent"):
        adapter.write(FULL_REBOOT, replace(RESOURCE, resource_id="Decoy"), payload, attempt)
    assert transport.writes == ()


@pytest.mark.parametrize(
    ("snapshot", "timestamp", "earliest", "latest", "inconsistent"),
    [
        (False, None, 1000, 1040, False),
        (False, 930, 1000, 1030, False),
        (False, 1110, 1010, 1040, False),
        (True, 800, 700, 900, False),
        (True, 1100, 1000, 1040, False),
        (True, None, None, 1040, False),
        (False, 899, 1000, 1040, True),
        (False, 1141, 1000, 1040, True),
        (True, 1141, None, 1040, True),
    ],
)
def test_query_observation_windows_follow_evidence_model_6_1(
    snapshot: bool,
    timestamp: int | None,
    earliest: int | None,
    latest: int,
    inconsistent: bool,
) -> None:
    adapter, transport = _adapter(None)
    profile = QUEUE_PROFILE if snapshot else FULL_PROFILE
    adapter = replace(adapter, profile=profile)
    fields = b"" if timestamp is None else f',"observed_at":{timestamp}'.encode()
    body = b'{"status":"ok","config":{},"boot_count":0,"version":7' + fields + b"}"
    transport.response = Delivered(body, 1000, 1040, "lab.device")
    (record,) = adapter.read_state(RESOURCE, ACTION)
    assert record.observed == ObservationWindow(earliest, latest)
    assert record.received_at == 1040
    assert record.source == EvidenceSource(
        "shadow" if snapshot else "device", ChannelKind.TARGET_QUERY, True
    )
    assert record.state_version == 7
    assert record.trust is (TrustLevel.ADVISORY if inconsistent else TrustLevel.TRUSTED)
    assert record.advisory_reasons == (
        {AdvisoryReason.CLOCK_INCONSISTENT} if inconsistent else set()
    )
    assert record.content_hash == content_hash("application/json", sha256(body).hexdigest())


@pytest.mark.parametrize("timestamp", [b"null", b"true", b"1.0", b'"1000"'])
def test_noninteger_query_timestamp_makes_the_answer_unreadable(timestamp: bytes) -> None:
    adapter, transport = _adapter(None)
    queries: tuple[tuple[bytes, Callable[[], tuple[EvidenceRecord, ...]]], ...] = (
        (
            b'{"status":"ok","config":{},"boot_count":0,"version":1',
            lambda: adapter.read_state(RESOURCE, ACTION),
        ),
        (
            b'{"status":"applied","operation_key":"operation-1"',
            lambda: adapter.operation_status(RESOURCE, KEY, ACTION),
        ),
        (
            b'{"status":"ok","events":[{"operation_key":"operation-1","effect_type":"device.rebooted"}]',
            lambda: adapter.effect_events(RESOURCE, KEY, ACTION),
        ),
    )
    for body, query in queries:
        transport.response = Delivered(
            body + b',"observed_at":' + timestamp + b"}", 10, 50, "lab.device"
        )
        assert query() == ()


def test_queue_status_and_events_use_the_hub_and_apply_live_timestamps() -> None:
    adapter, transport = _adapter(None)
    adapter = replace(adapter, profile=QUEUE_PROFILE)
    transport.response = Delivered(
        b'{"status":"never_executed","operation_key":"operation-1","observed_at":930}',
        1000,
        1040,
        "lab.device",
    )
    (status,) = adapter.operation_status(RESOURCE, KEY, ACTION)
    assert status.assertion is EvidenceAssertion.NEVER_EXECUTED
    assert status.correlation == Correlation(CorrelationKind.OPERATION_KEY, KEY)
    transport.response = Delivered(
        b'{"status":"ok","events":[{"operation_key":"operation-1","effect_type":"device.rebooted"}],'
        b'"observed_at":930}',
        1000,
        1040,
        "lab.device",
    )
    (event,) = adapter.effect_events(RESOURCE, KEY, ACTION)
    for record in (status, event):
        assert record.source == EvidenceSource("hub", ChannelKind.TARGET_QUERY, True)
        assert record.observed == ObservationWindow(1000, 1030)
        assert record.trust is TrustLevel.TRUSTED


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"status":"queued","observed_at":0}', EvidenceAssertion.QUEUED),
        (b'{"status":"rejected","code":"EXPIRED"}', EvidenceAssertion.REJECTED_OTHER),
        (b'{"status":"rejected","code":"STALE_FENCE"}', EvidenceAssertion.REJECTED_OTHER),
    ],
)
def test_queue_write_renders_key_and_expiry_and_uses_the_hub(
    body: bytes,
    expected: EvidenceAssertion,
) -> None:
    adapter, transport = _adapter(body)
    adapter = replace(adapter, profile=QUEUE_PROFILE)
    payload = to_canonical({"config": {"mode": "eco", "interval_s": 30}})
    rendering = adapter.render(QUEUE_UPDATE, RESOURCE, payload, KEY, 4010)
    assert canonical_bytes(rendering) == (
        b'{"config":{"interval_s":30,"mode":"eco"},"device":"Actual","expires_at":4010,'
        b'"operation":"update_config","operation_key":"operation-1"}'
    )
    digest = target_request_hash(
        QUEUE_PROFILE.adapter_id, QUEUE_PROFILE.adapter_version, KEY, rendering
    )
    record = adapter.write(
        QUEUE_UPDATE,
        RESOURCE,
        payload,
        AttemptRecord(ATTEMPT_ID, ACTION, 1, KEY, 10, 4010, digest),
    )
    assert transport.writes == (("credential", canonical_bytes(rendering)),)
    assert record.assertion is expected
    assert record.source == EvidenceSource("hub", ChannelKind.TARGET_EXCHANGE, True)
    assert record.trust is TrustLevel.TRUSTED
    assert record.observed == ObservationWindow(10, 50)
