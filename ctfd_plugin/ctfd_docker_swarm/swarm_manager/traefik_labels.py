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
        # Two routers, not one: "web" (plain HTTP, port 80) redirects to
        # "websecure" at the entrypoint level (see docker-stack.yml), but
        # that redirect target still needs its own router actually
        # listening on websecure with TLS enabled, or the redirected
        # request just 404s. Both routers point at the same backend
        # service - only the entrypoint/TLS config differs.
        f"traefik.http.routers.{service_name}.rule": rule,
        f"traefik.http.routers.{service_name}.entrypoints": "web",
        f"traefik.http.routers.{service_name}-secure.rule": rule,
        f"traefik.http.routers.{service_name}-secure.entrypoints": "websecure",
        f"traefik.http.routers.{service_name}-secure.tls": "true",
        f"traefik.http.routers.{service_name}-secure.service": service_name,
        f"traefik.http.services.{service_name}.loadbalancer.server.port": str(container_port),
    }
