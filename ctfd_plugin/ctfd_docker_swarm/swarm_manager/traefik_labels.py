def build_labels(service_name: str, subdomain: str, container_port: int) -> dict:
    rule = f"Host(`{subdomain}`)"
    return {
        "traefik.enable": "true",
        # A router with no entrypoints label attaches to every entrypoint
        # Traefik has - including the dashboard-only one - so a challenge
        # subdomain would otherwise also be reachable on the dashboard
        # port. Confirmed by hand: without this, a spawned challenge
        # responded on both the public port and the dashboard port.
        #
        # Only "web" (plain HTTP) - there's no websecure entrypoint or
        # TLS cert configured in docker-stack.yml, so a "-secure" router
        # here would just be dead weight with nothing sending it traffic.
        f"traefik.http.routers.{service_name}.rule": rule,
        f"traefik.http.routers.{service_name}.entrypoints": "web",
        f"traefik.http.services.{service_name}.loadbalancer.server.port": str(container_port),
    }
