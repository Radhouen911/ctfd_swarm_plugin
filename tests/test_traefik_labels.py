import importlib

import swarm_manager.traefik_labels as traefik_labels


def test_build_labels_produces_expected_dict():
    labels = traefik_labels.build_labels(
        service_name="chal-3-team-12",
        subdomain="team12-chal3.chal.ctf",
        container_port=8000,
    )

    assert labels == {
        "traefik.enable": "true",
        "traefik.http.routers.chal-3-team-12.rule": "Host(`team12-chal3.chal.ctf`)",
        "traefik.http.routers.chal-3-team-12.entrypoints": "web",
        "traefik.http.services.chal-3-team-12.loadbalancer.server.port": "8000",
    }


def test_build_labels_converts_port_to_string():
    labels = traefik_labels.build_labels("svc", "svc.chal.ctf", 5000)

    port_key = "traefik.http.services.svc.loadbalancer.server.port"
    assert labels[port_key] == "5000"
    assert isinstance(labels[port_key], str)


def test_build_labels_adds_secure_router_when_https_enabled(monkeypatch):
    monkeypatch.setenv("CTF_HTTPS_ENABLED", "true")
    importlib.reload(traefik_labels)
    try:
        labels = traefik_labels.build_labels("svc", "svc.chal.ctf", 5000)
        assert labels == {
            "traefik.enable": "true",
            "traefik.http.routers.svc.rule": "Host(`svc.chal.ctf`)",
            "traefik.http.routers.svc.entrypoints": "web",
            "traefik.http.services.svc.loadbalancer.server.port": "5000",
            "traefik.http.routers.svc-secure.rule": "Host(`svc.chal.ctf`)",
            "traefik.http.routers.svc-secure.entrypoints": "websecure",
            "traefik.http.routers.svc-secure.tls": "true",
            "traefik.http.routers.svc-secure.service": "svc",
        }
    finally:
        importlib.reload(traefik_labels)
