#!/usr/bin/env python
"""Developer command surface for local WorldWeaver workflows."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = ROOT.parent
SHARDS_ROOT = WORKSPACE_ROOT / "shards"
ENV_FILE = ROOT / ".env"
CLIENT_ENV_FILE = ROOT / "client-public" / ".env.local"
CLIENT_COMPOSE_FILE = ROOT / "docker-compose.yml"
LEGACY_STACK_COMPOSE_FILE = ROOT / "docker-compose.legacy.yml"
API_KEY_NAMES = ("OPENROUTER_API_KEY", "LLM_API_KEY", "OPENAI_API_KEY")
DEFAULT_LINT_SCOPE = ("src", "main.py")
DEFAULT_LINT_EXTENDED_SCOPE = (
    "src",
    "tests",
    "scripts",
    "alembic",
    "main.py",
)
DEFAULT_RUNTIME_DB_PATHS = ("worldweaver.db", "db/worldweaver.db")
DEFAULT_TEST_DB_PATHS = ("test_database.db", "test_env_integration.db")
HARNESS_COMMANDS = (
    "eval",
    "eval-smoke",
    "sweep",
    "llm-playtest",
    "benchmark-three-layer",
)
CLIENT_PROJECT = "ww_client"
PUBLIC_CLIENT_PORT = 5174


@dataclass(frozen=True)
class ShardSpec:
    dir_name: str
    shard_dir: Path
    compose_file: Path
    env_file: Path
    shard_type: str
    shard_id: str | None
    city_id: str | None
    backend_port: str | None

    @property
    def display_name(self) -> str:
        return self.city_id or self.dir_name


@dataclass(frozen=True)
class TravelReadiness:
    readable: bool
    registry_configured: bool
    registry_reachable: bool
    route_count: int
    available_route_count: int
    live_node_count: int
    reachable_node_count: int

    @property
    def ready(self) -> bool:
        return (
            self.readable
            and self.registry_configured
            and self.registry_reachable
            and self.available_route_count > 0
            and self.live_node_count > 0
            and self.reachable_node_count > 0
        )


def _load_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        data[key] = value
    return data


def _request_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, object] | list[object]:
    data = None
    request_headers = {"Content-Type": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers=request_headers, method=method
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8")
    if not body.strip():
        return {}
    parsed = json.loads(body)
    if isinstance(parsed, (dict, list)):
        return parsed
    return {}


def _normalize_host_accessible_url(url: str) -> str:
    candidate = str(url or "").strip()
    if not candidate:
        return ""
    parts = urllib.parse.urlsplit(candidate)
    hostname = parts.hostname or ""
    if hostname in {"host.docker.internal", "db", "postgres"}:
        replacement_host = "localhost"
        netloc = replacement_host
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        if parts.username:
            auth = parts.username
            if parts.password:
                auth = f"{auth}:{parts.password}"
            netloc = f"{auth}@{netloc}"
        return urllib.parse.urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
        )
    return candidate


def _print_result(kind: str, message: str) -> None:
    print(f"[{kind}] {message}")


def _print_legacy_stack_warning() -> None:
    _print_result(
        "WARN",
        "stack-* commands use docker-compose.legacy.yml. Prefer weave-up / weave-down / weave-logs for shard-first runtime.",
    )


def _normalize_database_url(url: str) -> str:
    normalized = str(url or "").strip()
    if normalized.startswith("postgresql://"):
        return normalized.replace("postgresql://", "postgresql+psycopg://", 1)
    return normalized


def _build_postgres_url_from_env(env_values: dict[str, str]) -> str:
    host = (os.environ.get("WW_DB_HOST") or env_values.get("WW_DB_HOST") or "").strip()
    name = (os.environ.get("WW_DB_NAME") or env_values.get("WW_DB_NAME") or "").strip()
    if not host or not name:
        return ""

    user = (
        os.environ.get("WW_DB_USER") or env_values.get("WW_DB_USER") or "postgres"
    ).strip() or "postgres"
    password = (
        os.environ.get("WW_DB_PASSWORD")
        or env_values.get("WW_DB_PASSWORD")
        or "postgres"
    )
    port = (
        os.environ.get("WW_DB_PORT") or env_values.get("WW_DB_PORT") or "5432"
    ).strip() or "5432"
    return _normalize_database_url(
        f"postgresql://{user}:{password}@{host}:{port}/{name}"
    )


def _resolve_database_url(*, explicit_url: str | None = None) -> str:
    candidate = str(explicit_url or "").strip()
    if candidate:
        return _normalize_database_url(candidate)

    env_values = _load_env_file(ENV_FILE)
    candidate = (
        os.environ.get("WW_DATABASE_URL")
        or env_values.get("WW_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or env_values.get("DATABASE_URL")
        or ""
    ).strip()
    if candidate:
        return _normalize_database_url(candidate)

    candidate = _build_postgres_url_from_env(env_values)
    if candidate:
        return candidate

    for rel in DEFAULT_RUNTIME_DB_PATHS:
        sqlite_candidate = ROOT / rel
        if sqlite_candidate.exists():
            return f"sqlite:///{sqlite_candidate}"

    return ""


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> int:
    executable = shutil.which(cmd[0]) or cmd[0]
    resolved = [executable, *cmd[1:]]
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.call(resolved, cwd=str(cwd or ROOT), env=merged_env)


def _has_api_key(file_env: dict[str, str]) -> bool:
    return any(
        (os.environ.get(name) or file_env.get(name) or "").strip()
        for name in API_KEY_NAMES
    )


def _resolve_compose_command() -> list[str] | None:
    docker_path = shutil.which("docker")
    if docker_path:
        try:
            rc = subprocess.call(
                [docker_path, "compose", "version"],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            rc = 1
        if rc == 0:
            return ["docker", "compose"]

    legacy = shutil.which("docker-compose")
    if legacy:
        try:
            rc = subprocess.call(
                [legacy, "version"],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            rc = 1
        if rc == 0:
            return ["docker-compose"]

    return None


def _compose(
    compose_cmd: list[str],
    *,
    project_name: str,
    compose_file: Path,
    args: list[str],
    env: dict[str, str] | None = None,
) -> int:
    return _run(
        [*compose_cmd, "-p", project_name, "-f", str(compose_file), *args],
        cwd=WORKSPACE_ROOT,
        env=env,
    )


def _load_shard_specs() -> list[ShardSpec]:
    specs: list[ShardSpec] = []
    if not SHARDS_ROOT.exists():
        return specs

    for shard_dir in sorted(path for path in SHARDS_ROOT.iterdir() if path.is_dir()):
        compose_file = shard_dir / "docker-compose.yml"
        env_file = shard_dir / ".env"
        if not compose_file.exists():
            continue
        env_values = _load_env_file(env_file)
        specs.append(
            ShardSpec(
                dir_name=shard_dir.name,
                shard_dir=shard_dir,
                compose_file=compose_file,
                env_file=env_file,
                shard_type=str(env_values.get("SHARD_TYPE") or "").strip() or "city",
                shard_id=(str(env_values.get("SHARD_ID") or "").strip() or None),
                city_id=(str(env_values.get("CITY_ID") or "").strip() or None),
                backend_port=(
                    str(env_values.get("BACKEND_PORT") or "").strip() or None
                ),
            )
        )
    return specs


def _shard_env(shard: ShardSpec) -> dict[str, str]:
    return _load_env_file(shard.env_file)


def _ollama_has_model(payload: object, model: str) -> bool:
    if not isinstance(payload, dict):
        return False
    desired = str(model or "").strip()
    if not desired:
        return True
    installed = {
        str(item.get("name") or item.get("model") or "").strip()
        for item in payload.get("models", [])
        if isinstance(item, dict)
    }
    return desired in installed or f"{desired}:latest" in installed


def _probe_ollama(
    host: str, port: int = 11434, timeout: float = 2.0, *, model: str = ""
) -> bool:
    """Does Ollama answer and contain the configured embedding model?"""
    if not host:
        return False
    try:
        with urllib.request.urlopen(
            f"http://{host}:{port}/api/tags", timeout=timeout
        ) as resp:
            if getattr(resp, "status", resp.getcode()) != 200:
                return False
            return _ollama_has_model(json.load(resp), model)
    except Exception:
        return False


def _wsl_default_gateway() -> str:
    """The WSL default-gateway IP — the Windows host in NAT mode, where a Windows-side
    Ollama answers. Empty when not on WSL / no default route."""
    try:
        out = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except Exception:
        return ""
    for line in out.splitlines():
        parts = line.split()
        if parts[:1] == ["default"] and "via" in parts:
            return parts[parts.index("via") + 1]
    return ""


def _resolve_embedder_env(shard: ShardSpec) -> dict[str, str]:
    """WSL→Windows Ollama reachability for a shard's agents (mirrors the familiars'
    wake-all.sh). The configured embedder host (often ``host.docker.internal``) frequently
    isn't reachable, which SILENTLY disables the drive vector — affect, relevance recall,
    and anchor-gating all go off and residents run stunted. Probe it; fall back to the WSL
    default gateway (the Windows host in NAT mode), where Ollama actually answers —
    recomputed each launch since that IP churns. Returns a ``{WW_EMBEDDING_URL: ...}``
    override (the agent service interpolates it over its env_file value) when a swap is
    needed, else ``{}`` (use the configured value as-is)."""
    url = str(_shard_env(shard).get("WW_EMBEDDING_URL") or "").strip()
    if not url:
        return {}
    parsed = urllib.parse.urlparse(url)
    host, port = parsed.hostname or "", parsed.port or 11434
    model = str(
        _shard_env(shard).get("WW_EMBEDDING_MODEL") or "nomic-embed-text"
    ).strip()
    # Always return a concrete URL (never {}): the agent service interpolates
    # ${WW_EMBEDDING_URL} over its env_file value, and compose's interpolation .env is the
    # launch CWD's, not the shard's — so an empty value here would blank the embedder.
    if _probe_ollama(host, port, model=model):
        _print_result(
            "PASS", f"embedder {host}:{port} reachable with {model} (drive vector ON)"
        )
        return {"WW_EMBEDDING_URL": url}
    gateway = _wsl_default_gateway()
    if gateway and _probe_ollama(gateway, port, model=model):
        resolved = parsed._replace(netloc=f"{gateway}:{port}").geturl()
        _print_result(
            "PASS",
            f"embedder {host} unavailable for {model} -> WSL gateway {gateway} (drive vector ON)",
        )
        return {"WW_EMBEDDING_URL": resolved}
    _print_result(
        "WARN",
        f"embedder {host} missing/unreachable for {model}, no gateway fallback (drive vector OFF -> neutral affect)",
    )
    return {"WW_EMBEDDING_URL": url}


def _resolve_world_shard(shards: list[ShardSpec]) -> ShardSpec | None:
    for shard in shards:
        if shard.dir_name == "ww_world" or shard.shard_type == "world":
            return shard
    return None


def _resolve_city_shard(
    shards: list[ShardSpec], requested: str | None
) -> ShardSpec | None:
    city_shards = [shard for shard in shards if shard.shard_type != "world"]
    if not city_shards:
        return None

    requested_key = str(requested or "").strip()
    if requested_key:
        requested_lower = requested_key.lower()
        for shard in city_shards:
            if (
                shard.dir_name.lower() == requested_lower
                or str(shard.city_id or "").lower() == requested_lower
            ):
                return shard
        return None

    preferred = os.environ.get("WW_DEV_CITY_SHARD", "").strip().lower()
    if preferred:
        for shard in city_shards:
            if (
                shard.dir_name.lower() == preferred
                or str(shard.city_id or "").lower() == preferred
            ):
                return shard

    # Alderbank is the maintained playable default. Keep SFO as the fallback
    # for older checkouts that do not have the fictional town yet.
    for default_name in ("ww_alderbank", "ww_sfo"):
        for shard in city_shards:
            if shard.dir_name == default_name:
                return shard

    return sorted(city_shards, key=lambda item: item.dir_name)[0]


def _validate_shard_spec(shard: ShardSpec, *, label: str) -> int:
    failures = 0
    if not shard.compose_file.exists():
        _print_result("FAIL", f"{label} compose file missing: {shard.compose_file}")
        failures += 1
    if not shard.env_file.exists():
        _print_result("FAIL", f"{label} env file missing: {shard.env_file}")
        failures += 1
    if not shard.backend_port:
        _print_result("FAIL", f"{label} BACKEND_PORT missing in {shard.env_file}")
        failures += 1
    return failures


def _local_backend_url(shard: ShardSpec) -> str:
    return f"http://localhost:{shard.backend_port}"


def _docker_host_backend_url(shard: ShardSpec) -> str:
    return f"http://host.docker.internal:{shard.backend_port}"


def _docker_network_backend_url(shard: ShardSpec) -> str:
    return f"http://{shard.dir_name}-backend:8000"


def _client_shard_prefix(shard: ShardSpec) -> str:
    suffix = shard.dir_name.removeprefix("ww_").replace("_", "-")
    return f"/ww-{suffix}"


def _client_shard_routes(
    shards: list[ShardSpec],
    *,
    target_for: Callable[[ShardSpec], str],
) -> str:
    """Describe same-origin browser routes without exposing runtime-only node URLs."""

    routes: dict[str, dict[str, str]] = {}
    for shard in shards:
        if shard.shard_type != "city":
            continue
        registry_id = _registry_shard_id(shard)
        # Development variants may share a city/registry identity. The first
        # canonical directory wins instead of letting a later stopped variant
        # silently steal the browser route.
        if registry_id in routes:
            continue
        prefix = _client_shard_prefix(shard)
        routes[registry_id] = {
            "prefix": prefix,
            "target": target_for(shard),
        }
    return json.dumps(routes, sort_keys=True, separators=(",", ":"))


def _backend_container_name(shard: ShardSpec) -> str:
    return f"{shard.dir_name}-backend-1"


def _backend_container_health_status(shard: ShardSpec) -> str:
    docker_path = shutil.which("docker")
    if not docker_path:
        return ""
    try:
        result = subprocess.run(
            [
                docker_path,
                "inspect",
                _backend_container_name(shard),
                "--format",
                "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
            ],
            cwd=str(WORKSPACE_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return ""
    if result.returncode != 0:
        return ""
    return str(result.stdout or "").strip().lower()


def _wait_for_backend_health(
    shard: ShardSpec, *, label: str, timeout_seconds: float = 120.0
) -> bool:
    url = f"{_local_backend_url(shard)}/health"
    deadline = time.time() + timeout_seconds
    last_error: str | None = None
    while time.time() < deadline:
        try:
            _request_json(url, timeout=3.0)
            _print_result("PASS", f"{label} healthy: {url}")
            return True
        except Exception as exc:  # pragma: no cover - status polling
            last_error = str(exc)
            container_status = _backend_container_health_status(shard)
            if container_status == "healthy":
                _print_result(
                    "PASS",
                    f"{label} healthy via docker: {_backend_container_name(shard)}",
                )
                return True
            time.sleep(1.0)
    if last_error:
        container_status = _backend_container_health_status(shard)
        suffix = f" (container={container_status})" if container_status else ""
        _print_result(
            "FAIL",
            f"{label} did not become healthy within {int(timeout_seconds)}s: {last_error}{suffix}",
        )
    else:
        _print_result(
            "FAIL", f"{label} did not become healthy within {int(timeout_seconds)}s"
        )
    return False


def _city_place_count(shard: ShardSpec) -> int | None:
    try:
        payload = _request_json(f"{_local_backend_url(shard)}/api/world/place-names")
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return int(payload.get("count", 0))
    except (TypeError, ValueError):
        return None


def _city_is_seeded(shard: ShardSpec) -> bool | None:
    count = _city_place_count(shard)
    if count is None:
        return None
    return count > 0


def _seed_city_shard(shard: ShardSpec, *, dry_run: bool) -> int:
    # weave-up is a readiness command, not a canon reset. An empty backend may be
    # filled from its city pack, but existing world rows and resident-owned files
    # must remain untouched. Destructive reset behavior belongs to explicit reset
    # commands where the operator can see and choose it.
    cmd = [
        sys.executable,
        "scripts/seed_world.py",
        "--shard-dir",
        str(shard.shard_dir),
        "--no-reset",
        "--no-residents",
    ]
    _print_result("INFO", f"auto-seeding shard: {' '.join(cmd)}")
    if dry_run:
        return 0
    return _run(cmd, cwd=ROOT)


def _restart_city_agent(
    compose_cmd: list[str],
    shard: ShardSpec,
    *,
    build: bool,
    env: dict[str, str] | None = None,
) -> int:
    args = ["up", "-d"]
    if build:
        args.append("--build")
    args.append("agent")
    runtime_env = {"WW_RUNTIME_PUBLIC_URL": _docker_host_backend_url(shard)}
    if env:
        runtime_env.update(env)
    return _compose(
        compose_cmd,
        project_name=shard.dir_name,
        compose_file=shard.compose_file,
        args=args,
        env=runtime_env,
    )


def _world_registry_url(world_shard: ShardSpec, city_shard: ShardSpec) -> str:
    env_values = _shard_env(city_shard)
    configured = _normalize_host_accessible_url(env_values.get("FEDERATION_URL", ""))
    if configured:
        return configured.rstrip("/")
    return _local_backend_url(world_shard).rstrip("/")


def _shard_public_url(shard: ShardSpec) -> str:
    env_values = _shard_env(shard)
    configured = str(env_values.get("WW_PUBLIC_URL", "")).strip()
    return configured or _local_backend_url(shard)


def _shard_client_url(shard: ShardSpec) -> str:
    """Return an explicitly advertised human client URL, if this node has one."""

    configured = str(_shard_env(shard).get("WW_CLIENT_URL", "")).strip()
    if configured:
        return configured
    return f"http://localhost:{PUBLIC_CLIENT_PORT}{_client_shard_prefix(shard)}"


def _federation_token(world_shard: ShardSpec, city_shard: ShardSpec) -> str:
    city_token = str(_shard_env(city_shard).get("FEDERATION_TOKEN", "")).strip()
    if city_token:
        return city_token
    return str(_shard_env(world_shard).get("FEDERATION_TOKEN", "")).strip()


def _federation_auth_headers(
    world_shard: ShardSpec,
    city_shard: ShardSpec,
    *,
    method: str,
    path: str,
    payload: dict[str, object],
    include_public_key: bool = False,
) -> dict[str, str] | None:
    """Prefer the city folder's node key, then fall back during migration."""
    env_values = _shard_env(city_shard)
    configured_key = str(env_values.get("WW_NODE_PRIVATE_KEY_PATH") or "").strip()
    if configured_key:
        key_path = Path(configured_key)
        if not key_path.is_absolute():
            key_path = city_shard.shard_dir / key_path
        if key_path.is_file():
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from src.services.federation_node_auth import signed_request_headers

            return signed_request_headers(
                node_id=_registry_shard_id(city_shard),
                private_key_path=key_path,
                method=method,
                path=path,
                body=json.dumps(payload).encode("utf-8"),
                include_public_key=include_public_key,
            )
    token = _federation_token(world_shard, city_shard)
    return {"X-Federation-Token": token} if token else None


def _registry_shard_id(shard: ShardSpec) -> str:
    env_values = _shard_env(shard)
    return str(
        env_values.get("SHARD_ID")
        or shard.shard_id
        or env_values.get("CITY_ID")
        or shard.city_id
        or shard.dir_name
    ).strip()


def _list_federation_shards(
    world_shard: ShardSpec, city_shard: ShardSpec
) -> list[dict[str, object]] | None:
    registry_url = _world_registry_url(world_shard, city_shard)
    try:
        payload = _request_json(f"{registry_url}/api/federation/shards")
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    shards = payload.get("shards")
    if not isinstance(shards, list):
        return None
    return [item for item in shards if isinstance(item, dict)]


def _registered_shard_entry(
    world_shard: ShardSpec, city_shard: ShardSpec
) -> dict[str, object] | None:
    registry_id = _registry_shard_id(city_shard)
    for item in _list_federation_shards(world_shard, city_shard) or []:
        if str(item.get("shard_id") or "").strip() == registry_id:
            return item
    return None


def _city_travel_readiness(city_shard: ShardSpec) -> TravelReadiness:
    try:
        payload = _request_json(
            f"{_local_backend_url(city_shard)}/api/world/travel/destinations"
        )
    except Exception:
        return TravelReadiness(False, False, False, 0, 0, 0, 0)
    if not isinstance(payload, dict):
        return TravelReadiness(False, False, False, 0, 0, 0, 0)

    registry = (
        payload.get("registry") if isinstance(payload.get("registry"), dict) else {}
    )
    routes = [
        route
        for route in list(payload.get("destinations") or [])
        if isinstance(route, dict)
    ]
    available_routes = [
        route
        for route in routes
        if str(route.get("availability") or "").strip() == "available"
    ]
    live_nodes = {
        (
            str(node.get("shard_id") or "").strip(),
            str(node.get("shard_url") or "").strip(),
        )
        for route in available_routes
        for node in list(route.get("nodes") or [])
        if isinstance(node, dict)
        and str(node.get("status") or "").strip() in {"healthy", "degraded"}
        and str(node.get("shard_id") or "").strip()
        and str(node.get("shard_url") or "").strip()
    }
    reachable_nodes: set[str] = set()
    for shard_id, shard_url in live_nodes:
        health_url = f"{_normalize_host_accessible_url(shard_url).rstrip('/')}/health"
        try:
            _request_json(health_url, timeout=2.0)
        except Exception:
            continue
        reachable_nodes.add(shard_id)
    return TravelReadiness(
        readable=True,
        registry_configured=bool(registry.get("configured")),
        registry_reachable=bool(registry.get("reachable")),
        route_count=len(routes),
        available_route_count=len(available_routes),
        live_node_count=len(live_nodes),
        reachable_node_count=len(reachable_nodes),
    )


def _register_city_shard(
    world_shard: ShardSpec, city_shard: ShardSpec, *, dry_run: bool
) -> bool:
    registry_url = _world_registry_url(world_shard, city_shard)
    path = "/api/federation/register"
    payload = {
        "shard_id": _registry_shard_id(city_shard),
        "shard_url": _docker_host_backend_url(city_shard),
        "client_url": _shard_client_url(city_shard) or None,
        "shard_type": "city",
        "city_id": city_shard.city_id,
    }
    _print_result(
        "INFO",
        f"registering city shard with federation root: {registry_url}/api/federation/register",
    )
    if dry_run:
        _print_result(
            "INFO", f"dry-run register payload: {json.dumps(payload, sort_keys=True)}"
        )
        return True
    headers = _federation_auth_headers(
        world_shard,
        city_shard,
        method="POST",
        path=path,
        payload=payload,
        include_public_key=True,
    )
    try:
        _request_json(
            f"{registry_url}{path}",
            method="POST",
            payload=payload,
            headers=headers,
            timeout=15.0,
        )
    except Exception as exc:
        _print_result(
            "WARN", f"federation register failed for {city_shard.dir_name}: {exc}"
        )
        return False
    _print_result("PASS", f"city shard registered: {_registry_shard_id(city_shard)}")
    return True


def _wait_for_federation_registration(
    world_shard: ShardSpec,
    city_shard: ShardSpec,
    *,
    timeout_seconds: float = 20.0,
) -> bool:
    deadline = time.time() + timeout_seconds
    last_status = "missing"
    while time.time() < deadline:
        entry = _registered_shard_entry(world_shard, city_shard)
        last_status = (
            str(entry.get("status") or "unknown").strip()
            if entry is not None
            else "missing"
        )
        if last_status in {"healthy", "degraded"}:
            _print_result(
                "PASS",
                f"federation sees {_registry_shard_id(city_shard)} as {last_status}",
            )
            return True
        time.sleep(1.0)
    _print_result(
        "FAIL",
        f"federation did not see {_registry_shard_id(city_shard)} become ready within {int(timeout_seconds)}s (status={last_status})",
    )
    return False


def _deregister_city_shard(
    world_shard: ShardSpec, city_shard: ShardSpec, *, dry_run: bool
) -> bool:
    registry_url = _world_registry_url(world_shard, city_shard)
    path = "/api/federation/deregister"
    payload = {"shard_id": _registry_shard_id(city_shard)}
    _print_result(
        "INFO",
        f"deregistering city shard from federation root: {registry_url}/api/federation/deregister",
    )
    if dry_run:
        _print_result(
            "INFO", f"dry-run deregister payload: {json.dumps(payload, sort_keys=True)}"
        )
        return True
    headers = _federation_auth_headers(
        world_shard,
        city_shard,
        method="POST",
        path=path,
        payload=payload,
    )
    try:
        _request_json(
            f"{registry_url}{path}",
            method="POST",
            payload=payload,
            headers=headers,
            timeout=15.0,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            _print_result(
                "WARN",
                f"city shard not registered at shutdown: {_registry_shard_id(city_shard)}",
            )
            return True
        _print_result(
            "WARN",
            f"federation deregister failed for {city_shard.dir_name}: HTTP {exc.code}",
        )
        return False
    except Exception as exc:
        _print_result(
            "WARN", f"federation deregister failed for {city_shard.dir_name}: {exc}"
        )
        return False
    _print_result("PASS", f"city shard deregistered: {_registry_shard_id(city_shard)}")
    return True


def _print_weave_status_for_shard(
    *,
    label: str,
    world_shard: ShardSpec,
    city_shard: ShardSpec,
    running_projects: set[str],
    require_travel: bool,
) -> bool:
    running = city_shard.dir_name in running_projects
    _print_result("INFO", f"{label}: {city_shard.dir_name} ({city_shard.display_name})")
    _print_result("INFO", f"  running: {'yes' if running else 'no'}")
    if not running:
        return False

    healthy = _wait_for_backend_health(
        city_shard, label=f"{city_shard.dir_name} backend", timeout_seconds=1.0
    )
    if not healthy:
        return False

    place_count = _city_place_count(city_shard)
    seeded_message = (
        "unknown" if place_count is None else ("yes" if place_count > 0 else "no")
    )
    if place_count is None:
        _print_result("INFO", "  seeded: unknown")
    else:
        _print_result("INFO", f"  seeded: {seeded_message} (place_count={place_count})")

    registry_entry = _registered_shard_entry(world_shard, city_shard)
    if registry_entry is None:
        _print_result("INFO", "  registered: no")
    else:
        _print_result(
            "INFO",
            f"  registered: yes ({registry_entry.get('status') or 'unknown'}) -> {registry_entry.get('shard_url') or 'unknown'}",
        )

    travel = _city_travel_readiness(city_shard)
    if not travel.readable:
        _print_result("INFO", "  federation discovery: unreadable")
    else:
        _print_result(
            "INFO",
            f"  federation discovery: {'reachable' if travel.registry_reachable else 'unreachable'} "
            f"({travel.available_route_count}/{travel.route_count} routes available, "
            f"{travel.reachable_node_count}/{travel.live_node_count} destination nodes directly reachable)",
        )

    registry_status = (
        str(registry_entry.get("status") or "").strip()
        if registry_entry is not None
        else ""
    )
    base_ready = bool(
        place_count
        and registry_entry is not None
        and registry_status in {"healthy", "degraded"}
        and travel.readable
        and travel.registry_configured
        and travel.registry_reachable
    )
    return base_ready and (travel.ready if require_travel else True)


def _client_proxy_env(
    *, world_shard: ShardSpec, city_shard: ShardSpec, all_shards: list[ShardSpec]
) -> dict[str, str]:
    env = {
        "VITE_PROXY_TARGET": _docker_network_backend_url(city_shard),
        "VITE_DEFAULT_SHARD_PREFIX": _client_shard_prefix(city_shard),
        "VITE_WW_WORLD_URL": _docker_network_backend_url(world_shard),
        "VITE_WW_SHARD_ROUTES": _client_shard_routes(
            all_shards,
            target_for=_docker_network_backend_url,
        ),
    }
    for shard in all_shards:
        if shard.dir_name == "ww_sfo":
            env["VITE_WW_SFO_URL"] = _docker_network_backend_url(shard)
        if shard.dir_name == "ww_pdx":
            env["VITE_WW_PDX_URL"] = _docker_network_backend_url(shard)
    return env


def _client_host_env(
    *, world_shard: ShardSpec, city_shard: ShardSpec, all_shards: list[ShardSpec]
) -> dict[str, str]:
    env = {
        "VITE_PROXY_TARGET": _local_backend_url(city_shard),
        "VITE_DEFAULT_SHARD_PREFIX": _client_shard_prefix(city_shard),
        "VITE_WW_WORLD_URL": _local_backend_url(world_shard),
        "VITE_WW_SHARD_ROUTES": _client_shard_routes(
            all_shards,
            target_for=_local_backend_url,
        ),
    }
    for shard in all_shards:
        if shard.dir_name == "ww_sfo":
            env["VITE_WW_SFO_URL"] = _local_backend_url(shard)
        if shard.dir_name == "ww_pdx":
            env["VITE_WW_PDX_URL"] = _local_backend_url(shard)
    return env


def _print_weave_summary(
    *,
    world_shard: ShardSpec,
    city_shard: ShardSpec,
    client_started: bool,
    agents_started: bool,
) -> None:
    _print_result("INFO", "Shard-first dev runtime")
    _print_result(
        "INFO",
        f"world root: {world_shard.dir_name} -> {_local_backend_url(world_shard)}",
    )
    _print_result(
        "INFO",
        f"city shard: {city_shard.dir_name} ({city_shard.display_name}) -> {_local_backend_url(city_shard)}",
    )
    if client_started:
        _print_result("INFO", f"public client: http://localhost:{PUBLIC_CLIENT_PORT}")
        _print_result(
            "INFO", f"default client API target: {_local_backend_url(city_shard)}"
        )
    if agents_started:
        _print_result(
            "INFO",
            "agents: requested; they will start after backend seed and registration checks",
        )
    else:
        _print_result(
            "INFO",
            "agents: not started (pass --agents when you intend to wake residents)",
        )
    _print_result(
        "INFO", f"world registry proxy target: {_local_backend_url(world_shard)}"
    )
    _print_result(
        "INFO",
        f"use 'python scripts/dev.py weave-logs --city {city_shard.dir_name}' to inspect stack logs",
    )


def _list_running_compose_projects(compose_cmd: list[str]) -> list[dict[str, str]]:
    try:
        result = subprocess.run(
            [*compose_cmd, "ls", "--format", "json"],
            cwd=str(WORKSPACE_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return []

    if result.returncode != 0:
        return []

    raw = result.stdout.strip()
    if not raw:
        return []

    try:
        payload = json.loads(raw)
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            return [payload]
    except json.JSONDecodeError:
        projects: list[dict[str, str]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                projects.append(item)
        return projects
    return []


def _warn_for_running_project_conflicts(
    *,
    compose_cmd: list[str],
    world_shard: ShardSpec,
    city_shard: ShardSpec,
    include_client: bool,
) -> None:
    running_projects = _list_running_compose_projects(compose_cmd)
    if not running_projects:
        return

    intended = {world_shard.dir_name, city_shard.dir_name}
    if include_client:
        intended.add(CLIENT_PROJECT)

    running_names = {
        str(item.get("Name") or item.get("name") or "").strip()
        for item in running_projects
    }
    running_names.discard("")

    already_running = sorted(name for name in intended if name in running_names)
    for name in already_running:
        _print_result("INFO", f"compose project already running: {name}")

    if "worldweaver_engine" in running_names:
        _print_result(
            "WARN",
            "legacy engine-root compose project 'worldweaver_engine' is already running. It can conflict with shard-first runtime assumptions.",
        )

    unrelated_shards = sorted(
        shard.dir_name
        for shard in _load_shard_specs()
        if shard.dir_name not in intended and shard.dir_name in running_names
    )
    for project_name in unrelated_shards:
        _print_result(
            "WARN",
            f"unrelated shard project already running: {project_name}. You may be looking at mixed shard state.",
        )


def _running_city_shard_projects(
    *,
    compose_cmd: list[str],
    exclude: set[str] | None = None,
) -> list[ShardSpec]:
    exclude_names = {name.strip() for name in (exclude or set()) if str(name).strip()}
    running_names = {
        str(item.get("Name") or item.get("name") or "").strip()
        for item in _list_running_compose_projects(compose_cmd)
    }
    running_names.discard("")
    return [
        shard
        for shard in _load_shard_specs()
        if shard.shard_type != "world"
        and shard.dir_name in running_names
        and shard.dir_name not in exclude_names
    ]


def _shard_depth(shard: ShardSpec) -> int:
    raw = str(_shard_env(shard).get("SHARD_DEPTH", "")).strip()
    if not raw:
        return 100
    try:
        return int(raw)
    except ValueError:
        return 100


def _ordered_city_shards(shards: list[ShardSpec]) -> list[ShardSpec]:
    return sorted(
        [shard for shard in shards if shard.shard_type != "world"],
        key=lambda shard: (_shard_depth(shard), shard.dir_name),
    )


def _ordered_unique_city_shards(shards: list[ShardSpec]) -> list[ShardSpec]:
    """Return one canonical runnable shard for each federation identity."""

    unique: list[ShardSpec] = []
    seen: set[str] = set()
    for shard in _ordered_city_shards(shards):
        registry_id = _registry_shard_id(shard)
        if registry_id in seen:
            continue
        seen.add(registry_id)
        unique.append(shard)
    return unique


def _registration_needs_refresh(
    entry: dict[str, object] | None, shard: ShardSpec
) -> bool:
    if entry is None or str(entry.get("status") or "").strip() not in {
        "healthy",
        "degraded",
    }:
        return True
    env_values = _shard_env(shard)
    configured_key = str(env_values.get("WW_NODE_PRIVATE_KEY_PATH") or "").strip()
    if configured_key:
        key_path = Path(configured_key)
        if not key_path.is_absolute():
            key_path = shard.shard_dir / key_path
        if key_path.is_file():
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from src.services.federation_node_auth import public_key_for_private_key

            if str(entry.get("public_key") or "").strip() != public_key_for_private_key(
                key_path
            ):
                return True
    registered_api = str(entry.get("shard_url") or "").rstrip("/")
    registered_client = str(entry.get("client_url") or "").rstrip("/")
    return registered_api != _docker_host_backend_url(shard).rstrip(
        "/"
    ) or registered_client != _shard_client_url(shard).rstrip("/")


def run_install() -> int:
    pip_rc = _run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
    if pip_rc != 0:
        return pip_rc
    public_rc = _run(["npm", "--prefix", "client-public", "install"])
    if public_rc != 0:
        return public_rc
    return _run(["npm", "--prefix", "client", "install"])


def run_static_checks() -> int:
    """Run baseline static checks that are expected to stay green."""
    build_rc = _run(["npm", "--prefix", "client", "run", "build"])
    if build_rc != 0:
        return build_rc
    public_rc = _run(["npm", "--prefix", "client-public", "run", "build"])
    if public_rc != 0:
        return public_rc
    return _run([sys.executable, "-m", "compileall", "src", "main.py"])


def run_lint(paths: list[str]) -> int:
    ruff_rc = _run([sys.executable, "-m", "ruff", "check", *paths])
    if ruff_rc != 0:
        return ruff_rc
    return _run([sys.executable, "-m", "black", "--check", *paths])


def run_gate3() -> int:
    """Run Gate 3 static health checks on canonical backend scope."""
    lint_rc = run_lint(list(DEFAULT_LINT_SCOPE))
    if lint_rc != 0:
        return lint_rc
    return run_static_checks()


def run_gate3_strict() -> int:
    """Run strict Gate 3 checks on extended backend scope."""
    lint_rc = run_lint(list(DEFAULT_LINT_EXTENDED_SCOPE))
    if lint_rc != 0:
        return lint_rc
    return run_static_checks()


def run_check() -> int:
    """Run the repository's normal static checks and backend test suite."""
    gate_rc = run_gate3_strict()
    if gate_rc != 0:
        return gate_rc
    return _run([sys.executable, "-m", "pytest", "-q"])


def run_preflight(*, require_docker: bool = False) -> int:
    failures = 0

    _print_result("INFO", f"Running preflight from: {ROOT}")

    # Tooling checks
    python_bin = sys.executable
    if python_bin:
        _print_result("PASS", f"python: {python_bin}")
    else:
        failures += 1
        _print_result("FAIL", "python executable unavailable in current shell")

    for tool in ("node", "npm"):
        path = shutil.which(tool)
        if path:
            _print_result("PASS", f"{tool}: {path}")
        else:
            failures += 1
            _print_result(
                "FAIL",
                f"{tool} not found in PATH (install Node.js and reopen your shell)",
            )

    compose_cmd = _resolve_compose_command()
    if compose_cmd:
        _print_result("PASS", f"docker compose: {' '.join(compose_cmd)}")
    elif require_docker:
        failures += 1
        _print_result(
            "FAIL",
            "docker compose unavailable (install Docker Desktop or docker-compose)",
        )
    else:
        _print_result(
            "WARN", "docker compose not found (optional for manual runtime path)"
        )

    # Env file checks
    if ENV_FILE.exists():
        _print_result("PASS", ".env present")
    else:
        failures += 1
        _print_result("FAIL", "missing .env (copy .env.example to .env)")

    if CLIENT_ENV_FILE.exists():
        _print_result("PASS", "client-public/.env.local present")
    else:
        _print_result(
            "WARN",
            "client-public/.env.local missing (create if you need client-only overrides)",
        )

    # API key checks (non-secret pass/fail only)
    file_env = _load_env_file(ENV_FILE)
    has_api_key = _has_api_key(file_env)
    if has_api_key:
        _print_result("PASS", "at least one API key is configured")
    else:
        failures += 1
        _print_result(
            "FAIL",
            "set one of OPENROUTER_API_KEY, LLM_API_KEY, or OPENAI_API_KEY in .env",
        )

    if failures:
        _print_result(
            "FAIL",
            f"preflight failed with {failures} blocking issue(s); fix and rerun",
        )
        return 1

    _print_result("PASS", "preflight passed")
    return 0


def run_stack_up(*, build: bool) -> int:
    _print_legacy_stack_warning()
    preflight_rc = run_preflight(require_docker=True)
    if preflight_rc != 0:
        return preflight_rc

    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    cmd = [
        *compose_cmd,
        "-p",
        "worldweaver_engine",
        "-f",
        str(LEGACY_STACK_COMPOSE_FILE),
        "up",
        "-d",
    ]
    if build:
        cmd.append("--build")
    return _run(cmd, cwd=WORKSPACE_ROOT)


def run_stack_restart(*, service: str | None) -> int:
    _print_legacy_stack_warning()
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    cmd = [
        *compose_cmd,
        "-p",
        "worldweaver_engine",
        "-f",
        str(LEGACY_STACK_COMPOSE_FILE),
        "restart",
    ]
    if service:
        cmd.append(service)
    return _run(cmd, cwd=WORKSPACE_ROOT)


def run_stack_down(*, volumes: bool) -> int:
    _print_legacy_stack_warning()
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    cmd = [
        *compose_cmd,
        "-p",
        "worldweaver_engine",
        "-f",
        str(LEGACY_STACK_COMPOSE_FILE),
        "down",
        "--remove-orphans",
    ]
    if volumes:
        cmd.append("--volumes")
    return _run(cmd, cwd=WORKSPACE_ROOT)


def run_stack_tunnel(*, build: bool) -> int:
    _print_legacy_stack_warning()
    """Start the docker stack and open a Cloudflare quick-tunnel to the client port.

    Requires `cloudflared` to be installed:
        Windows:  winget install Cloudflare.cloudflared
        macOS:    brew install cloudflare/cloudflare/cloudflared
        Linux:    https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/

    The tunnel URL is printed to the console. Share it to join from any device
    on any network (mobile data, different wifi, etc.). No router config needed.
    """
    import threading
    import time

    cloudflared = shutil.which("cloudflared")
    if not cloudflared:
        _print_result("FAIL", "cloudflared not found — install it first:")
        print("  Windows: winget install Cloudflare.cloudflared")
        print("  macOS:   brew install cloudflare/cloudflare/cloudflared")
        print(
            "  Linux:   https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
        )
        return 1

    # Start the docker stack first
    rc = run_stack_up(build=build)
    if rc != 0:
        return rc

    print()
    _print_result("INFO", "waiting for client to be ready on port 5173...")
    # Give the stack a moment to come up before starting the tunnel
    time.sleep(3)

    print()
    _print_result("INFO", "opening Cloudflare quick-tunnel → http://localhost:5173")
    print("  The public URL will appear below. Ctrl-C to close the tunnel.")
    print()

    tunnel_proc = subprocess.Popen(
        [cloudflared, "tunnel", "--url", "http://localhost:5173"],
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
    )

    def _stream_output() -> None:
        assert tunnel_proc.stdout
        for line in tunnel_proc.stdout:
            print(line, end="", flush=True)

    t = threading.Thread(target=_stream_output, daemon=True)
    t.start()

    try:
        tunnel_proc.wait()
    except KeyboardInterrupt:
        tunnel_proc.terminate()
        print()
        _print_result("INFO", "tunnel closed")

    return 0


def run_stack_logs(*, service: str | None, follow: bool) -> int:
    _print_legacy_stack_warning()
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    cmd = [
        *compose_cmd,
        "-p",
        "worldweaver_engine",
        "-f",
        str(LEGACY_STACK_COMPOSE_FILE),
        "logs",
    ]
    if follow:
        cmd.append("--follow")
    if service:
        cmd.append(service)
    return _run(cmd, cwd=WORKSPACE_ROOT)


def run_weave_up(
    *,
    city: str | None,
    build: bool,
    include_client: bool,
    start_agents: bool,
    dry_run: bool,
    all_cities: bool,
) -> int:
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    shards = _load_shard_specs()
    world_shard = _resolve_world_shard(shards)
    city_shard = _resolve_city_shard(shards, city)
    if world_shard is None:
        _print_result("FAIL", f"world shard not found under {SHARDS_ROOT}")
        return 1
    if city_shard is None:
        requested = f" matching '{city}'" if city else ""
        _print_result("FAIL", f"city shard not found{requested} under {SHARDS_ROOT}")
        return 1

    city_targets = _ordered_unique_city_shards(shards) if all_cities else [city_shard]

    failures = 0
    failures += _validate_shard_spec(world_shard, label="world shard")
    for target in city_targets:
        failures += _validate_shard_spec(
            target, label=f"city shard ({target.dir_name})"
        )
    if include_client and not CLIENT_COMPOSE_FILE.exists():
        _print_result("FAIL", f"client compose file missing: {CLIENT_COMPOSE_FILE}")
        failures += 1
    if failures:
        _print_result("FAIL", f"weave-up blocked by {failures} configuration issue(s)")
        return 1

    world_args = ["up", "-d"]
    city_args = ["up", "-d"]
    client_args = ["up", "-d", "client"]
    if build:
        world_args.append("--build")
        city_args.append("--build")
        client_args.append("--build")
    city_args.extend(["db", "backend"])

    _warn_for_running_project_conflicts(
        compose_cmd=compose_cmd,
        world_shard=world_shard,
        city_shard=city_shard,
        include_client=include_client,
    )

    client_env = _client_proxy_env(
        world_shard=world_shard, city_shard=city_shard, all_shards=shards
    )

    _print_weave_summary(
        world_shard=world_shard,
        city_shard=city_shard,
        client_started=include_client,
        agents_started=start_agents,
    )
    if all_cities:
        _print_result(
            "INFO",
            "fan-out city order: "
            + ", ".join(
                f"{target.dir_name}[depth={_shard_depth(target)}]"
                for target in city_targets
            ),
        )
    if dry_run:
        _print_result(
            "INFO",
            f"dry-run world command: {' '.join([*compose_cmd, '-p', world_shard.dir_name, '-f', str(world_shard.compose_file), *world_args])}",
        )
        for target in city_targets:
            _print_result(
                "INFO",
                f"dry-run city command: {' '.join([*compose_cmd, '-p', target.dir_name, '-f', str(target.compose_file), *city_args])}",
            )
        _print_result(
            "INFO",
            f"dry-run readiness check: wait for {_local_backend_url(world_shard)}/health",
        )
        for target in city_targets:
            _print_result(
                "INFO",
                f"dry-run readiness check: wait for {_local_backend_url(target)}/health",
            )
            _print_result(
                "INFO",
                f"dry-run non-destructive seed if needed: {sys.executable} scripts/seed_world.py --shard-dir {target.shard_dir} --no-reset --no-residents",
            )
            _print_result(
                "INFO",
                f"dry-run auto-register if needed: {_world_registry_url(world_shard, target)}/api/federation/register",
            )
            if start_agents:
                _print_result(
                    "INFO",
                    f"dry-run agent command after readiness: {' '.join([*compose_cmd, '-p', target.dir_name, '-f', str(target.compose_file), 'up', '-d', 'agent'])}",
                )
        if include_client:
            _print_result(
                "INFO",
                f"dry-run client command: {' '.join([*compose_cmd, '-p', CLIENT_PROJECT, '-f', str(CLIENT_COMPOSE_FILE), *client_args])}",
            )
        return 0

    world_rc = _compose(
        compose_cmd,
        project_name=world_shard.dir_name,
        compose_file=world_shard.compose_file,
        args=world_args,
    )
    if world_rc != 0:
        return world_rc
    if not dry_run and not _wait_for_backend_health(
        world_shard, label=f"{world_shard.dir_name} backend"
    ):
        return 1

    for target in city_targets:
        city_rc = _compose(
            compose_cmd,
            project_name=target.dir_name,
            compose_file=target.compose_file,
            args=city_args,
            env={"WW_RUNTIME_PUBLIC_URL": _docker_host_backend_url(target)},
        )
        if city_rc != 0:
            return city_rc
        if not dry_run and not _wait_for_backend_health(
            target, label=f"{target.dir_name} backend"
        ):
            return 1

        seeded = _city_is_seeded(target)
        if seeded is False:
            seed_rc = _seed_city_shard(target, dry_run=dry_run)
            if seed_rc != 0:
                return seed_rc
            if not _wait_for_backend_health(
                target, label=f"{target.dir_name} backend after seed"
            ):
                return 1
        elif seeded is None:
            _print_result(
                "WARN",
                f"could not determine seeded state for {target.dir_name}; skipping auto-seed",
            )

        registry_entry = _registered_shard_entry(world_shard, target)
        if _registration_needs_refresh(registry_entry, target):
            if not _register_city_shard(world_shard, target, dry_run=False):
                _print_result(
                    "FAIL",
                    f"agents remain stopped because registration failed: {target.dir_name}",
                )
                return 1
        else:
            _print_result(
                "PASS", f"city shard already registered: {_registry_shard_id(target)}"
            )

        if not _wait_for_federation_registration(world_shard, target):
            _print_result(
                "FAIL",
                f"agents remain stopped because federation readiness failed: {target.dir_name}",
            )
            return 1

        if start_agents:
            # Resolve a reachable embedder only when the operator explicitly wakes residents.
            # An unreachable embedder silently disables the drive vector, so keep this check
            # immediately beside the agent start rather than coupling it to backend readiness.
            embedder_env = _resolve_embedder_env(target)
            if (
                _restart_city_agent(
                    compose_cmd, target, build=build, env=embedder_env or None
                )
                != 0
            ):
                return 1
            _print_result("PASS", f"agents started after readiness: {target.dir_name}")

    if include_client:
        client_rc = _compose(
            compose_cmd,
            project_name=CLIENT_PROJECT,
            compose_file=CLIENT_COMPOSE_FILE,
            args=client_args,
            env=client_env,
        )
        if client_rc != 0:
            return client_rc

    _print_result("PASS", "weave-up finished")
    return 0


def run_weave_down(
    *,
    city: str | None,
    volumes: bool,
    include_client: bool,
    dry_run: bool,
    all_cities: bool,
) -> int:
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    shards = _load_shard_specs()
    world_shard = _resolve_world_shard(shards)
    city_shard = _resolve_city_shard(shards, city)
    if world_shard is None or city_shard is None:
        _print_result(
            "FAIL", "could not resolve world shard and city shard for weave-down"
        )
        return 1

    down_args = ["down", "--remove-orphans"]
    if volumes:
        down_args.append("--volumes")

    client_args = ["down", "--remove-orphans"]
    if volumes:
        client_args.append("--volumes")

    city_targets: list[ShardSpec]
    if all_cities:
        city_targets = list(reversed(_ordered_city_shards(shards)))
    else:
        city_targets = [city_shard]

    if dry_run:
        for target in city_targets:
            _deregister_city_shard(world_shard, target, dry_run=True)
        for target in city_targets:
            _print_result(
                "INFO",
                f"dry-run city down: {' '.join([*compose_cmd, '-p', target.dir_name, '-f', str(target.compose_file), *down_args])}",
            )
        _print_result(
            "INFO",
            f"dry-run world down: {' '.join([*compose_cmd, '-p', world_shard.dir_name, '-f', str(world_shard.compose_file), *down_args])}",
        )
        if include_client:
            _print_result(
                "INFO",
                f"dry-run client down: {' '.join([*compose_cmd, '-p', CLIENT_PROJECT, '-f', str(CLIENT_COMPOSE_FILE), *client_args])}",
            )
        if not all_cities:
            leftovers = _running_city_shard_projects(
                compose_cmd=compose_cmd,
                exclude={city_shard.dir_name},
            )
            for shard in leftovers:
                _print_result(
                    "WARN",
                    f"dry-run would leave unrelated city shard running: {shard.dir_name}. Use --all-cities to stop every city shard.",
                )
        return 0

    rc = 0
    if include_client and CLIENT_COMPOSE_FILE.exists():
        rc = _compose(
            compose_cmd,
            project_name=CLIENT_PROJECT,
            compose_file=CLIENT_COMPOSE_FILE,
            args=client_args,
        )
        if rc != 0:
            return rc

    for target in city_targets:
        _deregister_city_shard(world_shard, target, dry_run=False)
        rc = _compose(
            compose_cmd,
            project_name=target.dir_name,
            compose_file=target.compose_file,
            args=down_args,
        )
        if rc != 0:
            return rc

    rc = _compose(
        compose_cmd,
        project_name=world_shard.dir_name,
        compose_file=world_shard.compose_file,
        args=down_args,
    )
    if rc != 0:
        return rc

    if not all_cities:
        leftovers = _running_city_shard_projects(
            compose_cmd=compose_cmd,
            exclude={city_shard.dir_name},
        )
        for shard in leftovers:
            _print_result(
                "WARN",
                f"city shard still running after weave-down: {shard.dir_name}. Use --all-cities to stop every city shard.",
            )

    _print_result("PASS", "weave-down finished")
    return 0


def run_weave_status(
    *, city: str | None, all_cities: bool, strict: bool, require_travel: bool
) -> int:
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    shards = _load_shard_specs()
    world_shard = _resolve_world_shard(shards)
    city_shard = _resolve_city_shard(shards, city)
    if world_shard is None:
        _print_result("FAIL", f"world shard not found under {SHARDS_ROOT}")
        return 1
    if city_shard is None and not all_cities:
        requested = f" matching '{city}'" if city else ""
        _print_result("FAIL", f"city shard not found{requested} under {SHARDS_ROOT}")
        return 1

    running_projects = {
        str(item.get("Name") or item.get("name") or "").strip()
        for item in _list_running_compose_projects(compose_cmd)
        if isinstance(item, dict)
    }
    running_projects.discard("")

    _print_result("INFO", f"world shard: {world_shard.dir_name}")
    world_running = world_shard.dir_name in running_projects
    _print_result("INFO", f"  running: {'yes' if world_running else 'no'}")
    world_healthy = world_running and _wait_for_backend_health(
        world_shard, label=f"{world_shard.dir_name} backend", timeout_seconds=1.0
    )

    city_targets = (
        [shard for shard in shards if shard.shard_type != "world"]
        if all_cities
        else [city_shard]
    )
    cities_ready = True
    for target in city_targets:
        if target is None:
            continue
        cities_ready = (
            _print_weave_status_for_shard(
                label="city shard",
                world_shard=world_shard,
                city_shard=target,
                running_projects=running_projects,
                require_travel=require_travel,
            )
            and cities_ready
        )
    if CLIENT_PROJECT in running_projects:
        _print_result("INFO", "client: running")
    else:
        _print_result("INFO", "client: not running")
    if strict and not (world_healthy and cities_ready):
        requirement = (
            "health, seed, registration, federation discovery, and a live route"
            if require_travel
            else "health, seed, registration, and federation discovery"
        )
        _print_result("FAIL", f"strict readiness failed; required: {requirement}")
        return 1
    if strict:
        _print_result(
            "PASS",
            "strict readiness passed; agent processes were not started or inspected",
        )
    return 0


def run_weave_logs(*, city: str | None, target: str, follow: bool) -> int:
    compose_cmd = _resolve_compose_command()
    if not compose_cmd:
        _print_result("FAIL", "docker compose command unavailable")
        return 1

    shards = _load_shard_specs()
    world_shard = _resolve_world_shard(shards)
    city_shard = _resolve_city_shard(shards, city)
    if world_shard is None or city_shard is None:
        _print_result(
            "FAIL", "could not resolve world shard and city shard for weave-logs"
        )
        return 1

    log_args = ["logs"]
    if follow:
        log_args.append("--follow")

    if target == "world":
        return _compose(
            compose_cmd,
            project_name=world_shard.dir_name,
            compose_file=world_shard.compose_file,
            args=log_args,
        )
    if target == "client":
        return _compose(
            compose_cmd,
            project_name=CLIENT_PROJECT,
            compose_file=CLIENT_COMPOSE_FILE,
            args=[*log_args, "client"],
        )
    if target == "city-backend":
        return _compose(
            compose_cmd,
            project_name=city_shard.dir_name,
            compose_file=city_shard.compose_file,
            args=[*log_args, "backend"],
        )
    if target == "city-agent":
        return _compose(
            compose_cmd,
            project_name=city_shard.dir_name,
            compose_file=city_shard.compose_file,
            args=[*log_args, "agent"],
        )
    return _compose(
        compose_cmd,
        project_name=city_shard.dir_name,
        compose_file=city_shard.compose_file,
        args=log_args,
    )


def run_weave_client(*, city: str | None, lan: bool) -> int:
    shards = _load_shard_specs()
    world_shard = _resolve_world_shard(shards)
    city_shard = _resolve_city_shard(shards, city)
    if world_shard is None:
        _print_result("FAIL", f"world shard not found under {SHARDS_ROOT}")
        return 1
    if city_shard is None:
        requested = f" matching '{city}'" if city else ""
        _print_result("FAIL", f"city shard not found{requested} under {SHARDS_ROOT}")
        return 1

    failures = 0
    failures += _validate_shard_spec(world_shard, label="world shard")
    failures += _validate_shard_spec(city_shard, label="city shard")
    if failures:
        _print_result(
            "FAIL", f"weave-client blocked by {failures} configuration issue(s)"
        )
        return 1

    env = _client_host_env(
        world_shard=world_shard, city_shard=city_shard, all_shards=shards
    )
    _print_result(
        "INFO",
        f"starting public client on http://localhost:{PUBLIC_CLIENT_PORT} for {city_shard.dir_name} -> {_local_backend_url(city_shard)}",
    )
    _print_result("INFO", f"world registry target: {_local_backend_url(world_shard)}")

    cmd = ["npm", "--prefix", "client-public", "run", "dev"]
    if lan:
        cmd += ["--", "--host"]
    return _run(cmd, cwd=ROOT, env=env)


def _collect_db_reset_targets(*, include_test_dbs: bool) -> list[Path]:
    targets: list[Path] = []
    for rel_path in DEFAULT_RUNTIME_DB_PATHS:
        targets.append(ROOT / rel_path)

    env_values = _load_env_file(ENV_FILE)
    explicit_db_url = _resolve_database_url()
    if explicit_db_url.startswith("sqlite:///"):
        sqlite_path = explicit_db_url.removeprefix("sqlite:///")
        targets.append(Path(sqlite_path))

    custom_path_raw = (
        os.environ.get("WW_DB_PATH") or env_values.get("WW_DB_PATH") or ""
    ).strip()
    if custom_path_raw:
        custom = Path(custom_path_raw)
        if not custom.is_absolute():
            custom = ROOT / custom
        if ROOT in custom.resolve().parents or custom.resolve() == ROOT:
            targets.append(custom)

    if include_test_dbs:
        for rel_path in DEFAULT_TEST_DB_PATHS:
            targets.append(ROOT / rel_path)

    # De-duplicate while preserving order.
    seen: set[str] = set()
    deduped: list[Path] = []
    for target in targets:
        key = str(target.resolve())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(target)
    return deduped


def run_reset_data(*, confirm: bool, include_test_dbs: bool) -> int:
    configured_db_url = _resolve_database_url()
    if configured_db_url and not configured_db_url.startswith("sqlite:///"):
        _print_result(
            "WARN",
            f"reset-data only deletes local sqlite files; active database URL is {configured_db_url}",
        )
    targets = _collect_db_reset_targets(include_test_dbs=include_test_dbs)
    existing = [path for path in targets if path.exists()]

    if not existing:
        _print_result("PASS", "no local sqlite files matched reset targets")
        return 0

    if not confirm:
        _print_result("FAIL", "reset-data requires --yes to delete local sqlite files")
        for path in existing:
            _print_result("INFO", f"target: {path}")
        return 2

    for path in existing:
        path.unlink()
        _print_result("PASS", f"deleted {path}")
    return 0


def run_fact_audit(db_url: str | None = None) -> int:
    """Run read-only graph-fact audit and emit machine-readable JSON report."""
    try:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
    except ImportError:
        _print_result(
            "FAIL",
            "sqlalchemy is required for fact-audit (run: pip install sqlalchemy)",
        )
        return 1

    resolved_url = _resolve_database_url(explicit_url=db_url)

    if not resolved_url:
        _print_result(
            "FAIL",
            "No database URL found. Set WW_DATABASE_URL / DATABASE_URL or ensure a local sqlite DB exists.",
        )
        return 1

    try:
        engine = create_engine(
            resolved_url,
            connect_args=(
                {"check_same_thread": False} if "sqlite" in resolved_url else {}
            ),
        )
        Session = sessionmaker(bind=engine)
        with Session() as session:
            # Import here so dev.py can run without a full src install check upfront
            sys.path.insert(0, str(ROOT))
            from src.services.world_memory import audit_graph_facts

            report = audit_graph_facts(session)
        print(json.dumps(report, indent=2))
        anomalies = (
            report["duplicate_entity_key_count"]
            + report["duplicate_active_fact_count"]
            + report["orphan_fact_link_count"]
        )
        if anomalies > 0:
            _print_result(
                "WARN", f"fact-audit found {anomalies} anomaly(ies); see report above"
            )
            return 1
        _print_result("PASS", "fact-audit: no anomalies found")
        return 0
    except Exception as exc:
        _print_result("FAIL", f"fact-audit error: {exc}")
        return 1


def run_harness_workflow(
    harness_command: str,
    harness_args: list[str] | None = None,
    *,
    legacy_alias: bool = False,
) -> int:
    args = list(harness_args or [])

    if legacy_alias:
        _print_result(
            "WARN",
            (
                f"'{harness_command}' is a legacy alias. "
                f"Use: python scripts/dev.py harness {harness_command} ..."
            ),
        )

    if harness_command == "eval":
        return _run([sys.executable, "scripts/eval_narrative.py", "--enforce", *args])
    if harness_command == "eval-smoke":
        return _run(
            [
                sys.executable,
                "scripts/eval_narrative.py",
                "--smoke",
                "--enforce",
                *args,
            ],
        )
    if harness_command == "sweep":
        return _run([sys.executable, "playtest_harness/parameter_sweep.py", *args])
    if harness_command == "llm-playtest":
        return _run([sys.executable, "playtest_harness/llm_playtest.py", *args])
    if harness_command == "benchmark-three-layer":
        return _run([sys.executable, "scripts/benchmark_three_layer.py", *args])

    _print_result("FAIL", f"unknown harness command: {harness_command}")
    return 2


def main() -> int:
    # Legacy aliases need raw pass-through so option-like tokens are preserved
    # (e.g., `dev.py sweep --phase both`) without requiring `--`.
    if len(sys.argv) >= 2 and sys.argv[1] in HARNESS_COMMANDS:
        return run_harness_workflow(
            str(sys.argv[1]),
            list(sys.argv[2:]),
            legacy_alias=True,
        )

    parser = argparse.ArgumentParser(description="WorldWeaver dev command surface")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("install", help="install backend and client dependencies")
    sub.add_parser("preflight", help="validate local runtime prerequisites")
    weave_up_parser = sub.add_parser(
        "weave-up",
        help="start ww_world + one city shard + the client through the shard-first runtime path",
    )
    weave_up_parser.add_argument(
        "--city",
        default=None,
        help="city shard dir or CITY_ID to launch (default: WW_DEV_CITY_SHARD, then ww_sfo, then first city shard)",
    )
    weave_up_parser.add_argument(
        "--build",
        action="store_true",
        help="rebuild images before starting",
    )
    weave_up_parser.add_argument(
        "--no-client",
        action="store_true",
        help="start only ww_world + the city shard; skip the Vite client container",
    )
    weave_up_parser.add_argument(
        "--agents",
        action="store_true",
        help="explicitly start resident processes after backend health, seed, and registration checks pass",
    )
    weave_up_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved shard-first commands without executing them",
    )
    weave_up_parser.add_argument(
        "--all-cities",
        action="store_true",
        help="fan out across every city shard in topology order while keeping --city as the default client target",
    )
    weave_down_parser = sub.add_parser(
        "weave-down",
        help="stop the shard-first dev runtime started by weave-up",
    )
    weave_down_parser.add_argument(
        "--city",
        default=None,
        help="city shard dir or CITY_ID to stop (default resolution matches weave-up)",
    )
    weave_down_parser.add_argument(
        "--volumes",
        action="store_true",
        help="also remove compose volumes for the selected city/world/client projects",
    )
    weave_down_parser.add_argument(
        "--no-client",
        action="store_true",
        help="leave the dedicated client compose project alone",
    )
    weave_down_parser.add_argument(
        "--all-cities",
        action="store_true",
        help="also stop every other running city shard project",
    )
    weave_down_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved shard-first shutdown commands without executing them",
    )
    weave_logs_parser = sub.add_parser(
        "weave-logs",
        help="view logs for the shard-first runtime",
    )
    weave_logs_parser.add_argument(
        "--city",
        default=None,
        help="city shard dir or CITY_ID to inspect (default resolution matches weave-up)",
    )
    weave_logs_parser.add_argument(
        "--target",
        choices=("city", "city-backend", "city-agent", "world", "client"),
        default="city",
        help="which part of the shard-first runtime to inspect",
    )
    weave_logs_parser.add_argument(
        "--follow",
        action="store_true",
        help="stream log output",
    )
    weave_status_parser = sub.add_parser(
        "weave-status",
        help="inspect shard-first runtime readiness, seed state, and federation registration",
    )
    weave_status_parser.add_argument(
        "--city",
        default=None,
        help="city shard dir or CITY_ID to inspect (default resolution matches weave-up)",
    )
    weave_status_parser.add_argument(
        "--all-cities",
        action="store_true",
        help="report every city shard instead of only the selected city",
    )
    weave_status_parser.add_argument(
        "--strict",
        action="store_true",
        help="exit nonzero unless the world and selected city shards are healthy and the city is seeded, registered, and connected to federation discovery",
    )
    weave_status_parser.add_argument(
        "--require-travel",
        action="store_true",
        help="with --strict, also require at least one available route to a live destination node",
    )
    weave_client_parser = sub.add_parser(
        "weave-client",
        help="run the public commons client locally against the shard-first runtime",
    )
    weave_client_parser.add_argument(
        "--city",
        default=None,
        help="city shard dir or CITY_ID to target (default resolution matches weave-up)",
    )
    weave_client_parser.add_argument(
        "--lan",
        action="store_true",
        help="expose Vite on all interfaces for LAN access",
    )
    stack_up_parser = sub.add_parser(
        "stack-up",
        help="legacy engine-root docker compose stack (prefer weave-up for shard-first dev)",
    )
    stack_up_parser.add_argument(
        "--build",
        action="store_true",
        help="rebuild images before starting (needed when requirements.txt or package.json change)",
    )
    stack_restart_parser = sub.add_parser(
        "stack-restart", help="restart running services without rebuild (fast bounce)"
    )
    stack_restart_parser.add_argument(
        "service",
        nargs="?",
        help="optional service name (backend or client); omit for both",
    )
    stack_tunnel_parser = sub.add_parser(
        "stack-tunnel",
        help="start docker stack and open a Cloudflare quick-tunnel so you can join from any network (mobile data, etc.)",
    )
    stack_tunnel_parser.add_argument(
        "--build",
        action="store_true",
        help="rebuild images before starting",
    )
    stack_down_parser = sub.add_parser(
        "stack-down", help="stop legacy engine-root docker compose dev stack"
    )
    stack_down_parser.add_argument(
        "--volumes",
        action="store_true",
        help="also remove compose volumes",
    )
    stack_logs_parser = sub.add_parser(
        "stack-logs", help="view legacy engine-root docker compose logs"
    )
    stack_logs_parser.add_argument(
        "service", nargs="?", help="optional compose service name"
    )
    stack_logs_parser.add_argument(
        "--follow",
        action="store_true",
        help="stream log output",
    )
    backend_parser = sub.add_parser("backend", help="run backend server")
    backend_parser.add_argument(
        "--allow-insecure-dev",
        action="store_true",
        help="allow missing runtime keys for a disposable loopback backend",
    )
    backend_parser.add_argument(
        "--lan",
        action="store_true",
        help="bind to 0.0.0.0 so devices on the local network can reach the server",
    )
    client_parser = sub.add_parser(
        "client", help="run the public commons client dev server (:5174)"
    )
    client_parser.add_argument(
        "--lan",
        action="store_true",
        help="expose Vite dev server on all interfaces (for phone/LAN access)",
    )
    client_public_parser = sub.add_parser(
        "client-public",
        help="run the public commons client dev server (:5174; VITE_PROXY_TARGET selects the shard)",
    )
    client_public_parser.add_argument(
        "--lan",
        action="store_true",
        help="expose Vite dev server on all interfaces (for phone/LAN access)",
    )
    client_legacy_parser = sub.add_parser(
        "client-legacy",
        help="run the retired combined client locally for migration/debug work (:5173)",
    )
    client_legacy_parser.add_argument(
        "--lan",
        action="store_true",
        help="expose the legacy Vite server on all interfaces",
    )
    sub.add_parser("test", help="run backend test suite")
    sub.add_parser("build", help="build the supported public client")
    sub.add_parser(
        "static", help="run baseline static checks (client build + compileall)"
    )
    lint_parser = sub.add_parser(
        "lint",
        help="run ruff + black checks on explicit paths (or use --all for canonical scope)",
    )
    lint_parser.add_argument("paths", nargs="*", help="files/directories to lint")
    lint_parser.add_argument(
        "--all",
        action="store_true",
        help="lint canonical backend scope (src/api src/services src/models main.py)",
    )
    sub.add_parser(
        "lint-all",
        help="lint canonical backend scope (ruff + black check)",
    )
    sub.add_parser(
        "lint-extended",
        help="lint extended backend scope (src/api src/services src/models tests scripts main.py)",
    )
    sub.add_parser(
        "gate3",
        help="run Gate 3 static health checks (lint-all + static)",
    )
    sub.add_parser(
        "gate3-strict",
        help="run strict Gate 3 static health checks (lint-extended + static)",
    )
    sub.add_parser(
        "check",
        help="run static checks plus the complete backend test suite",
    )
    sub.add_parser("verify", help="run tests + baseline static checks")
    harness_parser = sub.add_parser(
        "harness",
        help="run optional harness/evaluation workflows (demoted from default path)",
    )
    harness_parser.add_argument("harness_command", choices=HARNESS_COMMANDS)
    harness_parser.add_argument(
        "harness_args",
        nargs=argparse.REMAINDER,
        help="arguments passed through to the harness workflow",
    )
    for legacy_command in HARNESS_COMMANDS:
        legacy = sub.add_parser(
            legacy_command,
            help=(f"legacy alias for 'harness {legacy_command}'"),
        )
        legacy.add_argument(
            "harness_args",
            nargs=argparse.REMAINDER,
            help="arguments passed through to the harness workflow",
        )
    fact_audit_parser = sub.add_parser(
        "fact-audit",
        help="scan world graph tables for canonicalization and dedupe anomalies (read-only)",
    )
    fact_audit_parser.add_argument(
        "--db-url",
        default=None,
        help="SQLAlchemy database URL (defaults to WW_DATABASE_URL / DATABASE_URL or local sqlite fallback)",
    )
    reset_parser = sub.add_parser(
        "reset-data", help="delete local runtime sqlite data files"
    )
    reset_parser.add_argument(
        "--yes",
        action="store_true",
        help="confirm deletion of matched files",
    )
    reset_parser.add_argument(
        "--include-test-dbs",
        action="store_true",
        help="also delete test sqlite files",
    )

    args = parser.parse_args()

    if args.command == "install":
        return run_install()
    if args.command == "preflight":
        return run_preflight()
    if args.command == "weave-up":
        return run_weave_up(
            city=getattr(args, "city", None),
            build=bool(args.build),
            include_client=not bool(getattr(args, "no_client", False)),
            start_agents=bool(getattr(args, "agents", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            all_cities=bool(getattr(args, "all_cities", False)),
        )
    if args.command == "weave-down":
        return run_weave_down(
            city=getattr(args, "city", None),
            volumes=bool(args.volumes),
            include_client=not bool(getattr(args, "no_client", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            all_cities=bool(getattr(args, "all_cities", False)),
        )
    if args.command == "weave-logs":
        return run_weave_logs(
            city=getattr(args, "city", None),
            target=str(getattr(args, "target", "city")),
            follow=bool(getattr(args, "follow", False)),
        )
    if args.command == "weave-status":
        if bool(getattr(args, "require_travel", False)) and not bool(
            getattr(args, "strict", False)
        ):
            parser.error("weave-status --require-travel also requires --strict")
        return run_weave_status(
            city=getattr(args, "city", None),
            all_cities=bool(getattr(args, "all_cities", False)),
            strict=bool(getattr(args, "strict", False)),
            require_travel=bool(getattr(args, "require_travel", False)),
        )
    if args.command == "weave-client":
        return run_weave_client(
            city=getattr(args, "city", None),
            lan=bool(getattr(args, "lan", False)),
        )
    if args.command == "stack-up":
        return run_stack_up(build=bool(args.build))
    if args.command == "stack-restart":
        return run_stack_restart(
            service=(str(args.service).strip() if args.service else None)
        )
    if args.command == "stack-tunnel":
        return run_stack_tunnel(build=bool(args.build))
    if args.command == "stack-down":
        return run_stack_down(volumes=bool(args.volumes))
    if args.command == "stack-logs":
        return run_stack_logs(
            service=(str(args.service).strip() if args.service else None),
            follow=bool(args.follow),
        )
    if args.command == "backend":
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--reload",
            "--port",
            "8000",
        ]
        if args.lan and args.allow_insecure_dev:
            parser.error("--allow-insecure-dev is only available on loopback")
        (ROOT / "db").mkdir(exist_ok=True)
        # Bind the engine to the same database Alembic will migrate.
        if (ROOT / ".env").is_file() and os.getenv("PYTHON_DOTENV_DISABLED") != "1":
            cmd += ["--env-file", str(ROOT / ".env")]
        if args.lan:
            cmd += ["--host", "0.0.0.0"]
            return _run(cmd, env={"WW_ALLOW_INSECURE_DEV": "false"})
        if args.allow_insecure_dev:
            cmd += ["--host", "127.0.0.1"]
            return _run(cmd, env={"WW_ALLOW_INSECURE_DEV": "true"})
        return _run(cmd)
    if args.command == "client":
        cmd = ["npm", "--prefix", "client-public", "run", "dev"]
        if getattr(args, "lan", False):
            cmd += ["--", "--host"]
        return _run(cmd)
    if args.command == "client-public":
        cmd = ["npm", "--prefix", "client-public", "run", "dev"]
        if getattr(args, "lan", False):
            cmd += ["--", "--host"]
        return _run(cmd)
    if args.command == "client-legacy":
        cmd = ["npm", "--prefix", "client", "run", "dev"]
        if getattr(args, "lan", False):
            cmd += ["--", "--host"]
        return _run(cmd)
    if args.command == "test":
        return _run([sys.executable, "-m", "pytest", "-q"])
    if args.command == "build":
        return _run(["npm", "--prefix", "client-public", "run", "build"])
    if args.command == "static":
        return run_static_checks()
    if args.command == "lint":
        lint_paths = list(args.paths)
        if args.all:
            lint_paths.extend(DEFAULT_LINT_SCOPE)

        # Preserve first occurrence order while removing duplicates.
        seen: set[str] = set()
        ordered_paths: list[str] = []
        for path in lint_paths:
            if path not in seen:
                ordered_paths.append(path)
                seen.add(path)

        if not ordered_paths:
            ordered_paths = list(DEFAULT_LINT_SCOPE)

        return run_lint(ordered_paths)
    if args.command == "lint-all":
        return run_lint(list(DEFAULT_LINT_SCOPE))
    if args.command == "lint-extended":
        return run_lint(list(DEFAULT_LINT_EXTENDED_SCOPE))
    if args.command == "gate3":
        return run_gate3()
    if args.command == "gate3-strict":
        return run_gate3_strict()
    if args.command == "check":
        return run_check()
    if args.command == "verify":
        test_rc = _run([sys.executable, "-m", "pytest", "-q"])
        if test_rc != 0:
            return test_rc
        return run_static_checks()
    if args.command == "harness":
        return run_harness_workflow(
            str(args.harness_command),
            list(args.harness_args),
            legacy_alias=False,
        )
    if args.command in HARNESS_COMMANDS:
        return run_harness_workflow(
            str(args.command),
            list(args.harness_args),
            legacy_alias=True,
        )
    if args.command == "fact-audit":
        return run_fact_audit(db_url=getattr(args, "db_url", None))
    if args.command == "reset-data":
        return run_reset_data(
            confirm=bool(args.yes),
            include_test_dbs=bool(args.include_test_dbs),
        )

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
