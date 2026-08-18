from swarm_manager.traefik_labels import build_labels


def test_build_labels_produces_expected_dict():
    labels = build_labels(
        service_name="chal-3-team-12",
        subdomain="team12-chal3.chal.ctf",
        container_port=8000,
    )

    assert labels == {
        "traefik.enable": "true",
        "traefik.http.routers.chal-3-team-12.rule": "Host(`team12-chal3.chal.ctf`)",
        "traefik.http.routers.chal-3-team-12.entrypoints": "web",
        "traefik.http.routers.chal-3-team-12-secure.rule": "Host(`team12-chal3.chal.ctf`)",
        "traefik.http.routers.chal-3-team-12-secure.entrypoints": "websecure",
        "traefik.http.routers.chal-3-team-12-secure.tls": "true",
        "traefik.http.routers.chal-3-team-12-secure.service": "chal-3-team-12",
        "traefik.http.services.chal-3-team-12.loadbalancer.server.port": "8000",
    }


def test_build_labels_converts_port_to_string():
    labels = build_labels("svc", "svc.chal.ctf", 5000)

    port_key = "traefik.http.services.svc.loadbalancer.server.port"
    assert labels[port_key] == "5000"
    assert isinstance(labels[port_key], str)
