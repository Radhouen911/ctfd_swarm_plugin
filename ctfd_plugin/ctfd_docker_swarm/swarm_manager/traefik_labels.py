import os

# Set to "true" only when Traefik is actually deployed with
# docker-stack.ssl.yml (a websecure entrypoint exists). Deploying the
# plain docker-stack.yml instead while this is still "true" makes every
# router reference a nonexistent entrypoint - Traefik shows the router
# as an error ("entryPoint websecure doesn't exist") instead of routing
# anything, confirmed by hand. Keep this in sync with whichever stack
# file is actually running.
HTTPS_ENABLED = os.environ.get("CTF_HTTPS_ENABLED", "false").lower() == "true"


def build_labels(service_name: str, subdomain: str, container_port: int) -> dict:
    rule = f"Host(`{subdomain}`)"
    labels = {
        "traefik.enable": "true",
        # A router with no entrypoints label attaches to every entrypoint
        # Traefik has - including the dashboard-only one - so a challenge
        # subdomain would otherwise also be reachable on the dashboard
        # port. Confirmed by hand: without this, a spawned challenge
        # responded on both the public port and the dashboard port.
        f"traefik.http.routers.{service_name}.rule": rule,
        f"traefik.http.routers.{service_name}.entrypoints": "web",
        f"traefik.http.services.{service_name}.loadbalancer.server.port": str(container_port),
    }
    if HTTPS_ENABLED:
        labels.update({
            f"traefik.http.routers.{service_name}-secure.rule": rule,
            f"traefik.http.routers.{service_name}-secure.entrypoints": "websecure",
            f"traefik.http.routers.{service_name}-secure.tls": "true",
            f"traefik.http.routers.{service_name}-secure.service": service_name,
        })
    return labels
