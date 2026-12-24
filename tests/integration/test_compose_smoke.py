"""Exercise the running Compose API/worker and check network boundaries."""

import asyncio
import json
import os
import subprocess
from dataclasses import asdict

import httpx
import pytest

from actraforge.domain import ActionResolution, Attribution
from integration.test_runtime_integration import DEFINITION, MODE
from lab.simulator.target import QUEUE_FEATURES, DeviceState
from lab.simulator.truth import TruthKind
from lab_support import TruthView

_CONTROL = """
import os
import sys
import urllib.request

path, payload = sys.argv[1:]
request = urllib.request.Request(
    "http://127.0.0.1:8082" + path,
    data=payload.encode(),
    headers={"X-Control-Secret": os.environ["ACTRAFORGE_CONTROL_SECRET"]},
    method="POST",
)
with urllib.request.urlopen(request, timeout=5) as response:
    sys.stdout.buffer.write(response.read())
"""

_API_ISOLATION = """
import os
import socket
import sys

assert "ACTRAFORGE_TARGET_CREDENTIAL" not in os.environ
for host, port in (
    ("simulator", 8081),
    ("simulator", 8082),
    *(("host.docker.internal", int(port)) for port in sys.argv[1:]),
):
    try:
        connection = socket.create_connection((host, port), timeout=2)
    except (socket.gaierror, ConnectionRefusedError, TimeoutError):
        continue
    with connection:
        raise AssertionError(f"API can connect to {host}:{port}")
"""

_WORKER_CONNECTS = """
import socket

with socket.create_connection(("simulator", 8081), timeout=2):
    pass
"""


def _compose_python(service: str, code: str, *args: str) -> bytes:
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "compose.yaml",
            "exec",
            "-T",
            service,
            "python",
            "-c",
            code,
            *args,
        ],
        check=True,
        stdout=subprocess.PIPE,
        timeout=30,
    )
    return result.stdout


@pytest.mark.skipif(
    os.environ.get("ACTRAFORGE_COMPOSE_SMOKE") != "1",
    reason="Set ACTRAFORGE_COMPOSE_SMOKE=1",
)
def test_f01_compose_api_worker_and_network_isolation() -> None:
    _compose_python(
        "api",
        _API_ISOLATION,
        os.environ.get("ACTRAFORGE_WIRE_PORT", "18081"),
        os.environ.get("ACTRAFORGE_CONTROL_PORT", "18082"),
        os.environ.get("ACTRAFORGE_POSTGRES_PORT", "5432"),
        os.environ.get("ACTRAFORGE_TEMPORAL_PORT", "7233"),
    )
    _compose_python("worker", _WORKER_CONNECTS)
    credential = os.environ.get("ACTRAFORGE_TARGET_CREDENTIAL", "dev-target-credential")
    tenant = os.environ.get("ACTRAFORGE_TARGET_TENANT", "tenant-1")
    _compose_python(
        "simulator",
        _CONTROL,
        "/world",
        json.dumps(
            {
                "features": asdict(QUEUE_FEATURES),
                "credentials": {credential: tenant},
                "devices": [asdict(DeviceState(tenant, "dev-1"))],
            }
        ),
    )

    async def run() -> None:
        url = os.environ.get("ACTRAFORGE_API_URL", "http://127.0.0.1:18000")
        headers = {"Authorization": "Bearer dev-only-agent-token"}
        async with httpx.AsyncClient(base_url=url, headers=headers) as api:
            admitted = await api.post(
                "/v1/actions",
                json={
                    "definition": DEFINITION,
                    "payload": {"device": "dev-1", "config": asdict(MODE)},
                },
            )
            assert admitted.status_code == 202, admitted.text
            route = f"/v1/actions/{admitted.json()['action_id']}"
            async with asyncio.timeout(18):
                while True:
                    status = await api.get(route)
                    assert status.status_code == 200, status.text
                    result = status.json()
                    if result["lifecycle"] == "CLOSED":
                        break
                    await asyncio.sleep(0.1)
            assert result["resolution"] == ActionResolution.VERIFIED
            assert result["attribution"] == Attribution.ATTRIBUTED

    try:
        asyncio.run(run())
    finally:
        truth = TruthView.from_json(_compose_python("simulator", _CONTROL, "/truth", "{}"))
    assert sum(entry.kind is TruthKind.WRITE_SENT for entry in truth.truth) == 1
    assert sum(entry.kind is TruthKind.WRITE_ACCEPTED for entry in truth.truth) == 1
