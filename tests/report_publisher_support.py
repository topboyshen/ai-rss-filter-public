"""Reference publisher resolution independent of the optimized implementation."""

from services import provenance_shadow as provenance


def legacy_resolve_publisher(source_uri, source_name="", *, config=None):
    """Frozen resolver; unchanged host/trust primitives are borrowed only."""
    registry = provenance._normalize_registry(config)
    host = provenance._uri_host(source_uri)
    domain_matches = [
        (domain, metadata) for domain, metadata in registry["domains"].items()
        if host == domain or host.endswith("." + domain)
    ]
    if domain_matches:
        _match, metadata = max(domain_matches, key=lambda item: (len(item[0]), item[0]))
        group, source_class, scopes = metadata
        return dict(publisher_group=group, publisher_basis="registry_domain",
                    source_class=source_class, first_party_scopes=list(scopes))
    route_matches = []
    for path in provenance._trusted_route_candidates(source_uri, source_name):
        route_matches.extend(
            (route, metadata) for route, metadata in registry["routes"].items()
            if provenance._path_matches(path, route)
        )
    if route_matches:
        _match, metadata = max(route_matches, key=lambda item: (len(item[0]), item[0]))
        group, source_class, scopes = metadata
        return dict(publisher_group=group, publisher_basis="registry_route",
                    source_class=source_class, first_party_scopes=list(scopes))
    publisher_domain = provenance._registrable_domain(host)
    if publisher_domain:
        domain_group = f"domain:{publisher_domain}"
        if len(domain_group) > 128:
            domain_group = "domainhash:" + provenance._fingerprint({"domain": publisher_domain})
        return dict(publisher_group=domain_group, publisher_basis="registrable_domain",
                    source_class="unknown", first_party_scopes=[])
    return dict(publisher_group="unknown", publisher_basis="unknown",
                source_class="unknown", first_party_scopes=[])
