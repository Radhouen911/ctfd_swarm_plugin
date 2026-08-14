def build_labels(service_name: str, subdomain: str, container_port: int) -> dict:
    return {
        "traefik.enable": "true",
        f"traefik.http.routers.{service_name}.rule": f"Host(`{subdomain}`)",
        f"traefik.http.services.{service_name}.loadbalancer.server.port": str(container_port),
    }
