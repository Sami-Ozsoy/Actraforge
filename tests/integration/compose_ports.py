"""Check the base Compose stack's published ports in CI and the smoke test."""

import json
import subprocess


def assert_base_compose_ports() -> None:
    """Require the API to be the only service publishing ports, on IPv4 loopback."""
    config = subprocess.check_output(
        ["docker", "compose", "-f", "compose.yaml", "config", "--format", "json"],
        timeout=30,
    )
    services = json.loads(config)["services"]
    published = {
        name: service["ports"] for name, service in services.items() if service.get("ports")
    }
    assert published.keys() == {"api"}, published
    assert all(port["host_ip"] == "127.0.0.1" for port in published["api"]), published["api"]


if __name__ == "__main__":
    assert_base_compose_ports()
