def build_labels(service_name: str, subdomain: str, container_port: int) -> dict:
    return {
        "traefik.enable": "true",
        f"traefik.http.routers.{service_name}.rule": f"Host(`{subdomain}`)",
        # A router with no entrypoints label attaches to every entrypoint
        # Traefik has - including the dashboard-only one - so a challenge
        # subdomain would otherwise also be reachable on the dashboard
        # port. Confirmed by hand: without this, a spawned challenge
        # responded on both the public port and the dashboard port.
        f"traefik.http.routers.{service_name}.entrypoints": "web",
        f"traefik.http.services.{service_name}.loadbalancer.server.port": str(container_port),
    }
