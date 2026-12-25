# Copyright (c) 2026 Sandro G. All rights reserved.
# Licensed under AGPLv3 / Commercial Dual License.
from fastapi import FastAPI, Query, HTTPException, Request, Header
from fastapi.responses import HTMLResponse, JSONResponse
from contextlib import asynccontextmanager
import httpx
import asyncio
import json
import os
import time
import secrets
import jwt
import hashlib
from typing import Dict, Any, List, Optional
from a2a.client import A2ACardResolver
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

from irca_sdk.config import BFAConfig
from irca_sdk.router.embedder import LocalEmbedder, DummyEmbedder, OpenAIEmbedder
from irca_sdk.router.search import BFASemanticRouter
from irca_sdk.core.paseto import sign_paseto_v4_public, verify_paseto_v4_public

# Global application dependencies
CONFIG = BFAConfig()
EMBEDDER = None
ROUTER = None

# Global system trace logs
SYSTEM_LOGS: List[Dict[str, Any]] = []

# Global in-memory Langsmith token usage accumulator
AGGREGATED_TOKENS = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0
}

def add_system_log(event_type: str, source: str, message: str, details: Any = None):
    import time
    t_str = time.strftime("%H:%M:%S")
    log_entry = {
        "timestamp": t_str,
        "event_type": event_type, # "REGISTRATION", "DISCOVERY", "EXECUTION", "SYSTEM", "ERROR"
        "source": source,
        "message": message,
        "details": details
    }
    SYSTEM_LOGS.append(log_entry)
    if len(SYSTEM_LOGS) > 200:
        SYSTEM_LOGS.pop(0)
    
    # Clean semantic log output for Docker & console observability
    det_str = f" | {details}" if details else ""
    print(f"[{t_str}] [{event_type}] [{source}] {message}{det_str}", flush=True)

# Configurable parameter extractors to map natural language query patterns to DET parameters.
# In a production environment, this can be customized in BFAConfig or loaded dynamically.
DYNAMIC_PARAMETER_EXTRACTORS: Dict[str, str] = {
    "customer_id": r"customer\s+(?:id-)?(\w+)",
    "campaign_id": r"campaign\s+(\S+)"
}

REGISTRY_DB_PATH = os.getenv("BFA_REGISTRY_DB_PATH", "bfa_registry_db.json")

# Ephemeral keys generated on load (unless loaded from env/files)
GATEWAY_PRIVATE_KEY = ed25519.Ed25519PrivateKey.generate()
GATEWAY_PUBLIC_KEY = GATEWAY_PRIVATE_KEY.public_key()

# Memory databases for challenge-response handshake
CHALLENGES: Dict[str, str] = {} # node_id -> challenge_hex
REGISTERED_NODES: Dict[str, Dict[str, Any]] = {} # node_id -> {"public_key": ed25519_pubkey_obj, "channels": list}

class BFAStorageManager:
    """
    Manages persistence of registered endpoints.
    Supports standard local JSON files and DynamoDB-based storage with Optimistic Locking.
    """
    @staticmethod
    def load_registry() -> Dict[str, Any]:
        table_name = os.getenv("BFA_DYNAMODB_TABLE")
        if table_name:
            try:
                import boto3
                dynamodb = boto3.resource("dynamodb")
                table = dynamodb.Table(table_name)
                response = table.get_item(Key={"registry_id": "default"})
                item = response.get("Item")
                if item:
                    return {
                        "agent_endpoints": item.get("agent_endpoints", []),
                        "mcp_endpoints": item.get("mcp_endpoints", []),
                        "version": int(item.get("version", 1))
                    }
                return {"agent_endpoints": [], "mcp_endpoints": [], "version": 1}
            except Exception as e:
                print(f"BFAStorageManager: Error loading from DynamoDB: {e}")
                return {"agent_endpoints": [], "mcp_endpoints": [], "version": 1}
        else:
            db_path = os.getenv("BFA_REGISTRY_DB_PATH", REGISTRY_DB_PATH)
            if os.path.isdir(db_path):
                db_path = os.path.join(db_path, "bfa_registry_db.json")
            if not os.path.exists(db_path):
                return {"agent_endpoints": [], "mcp_endpoints": [], "version": 1}
            try:
                with open(db_path, "r") as f:
                    data = json.load(f)
                    return {
                        "agent_endpoints": data.get("agent_endpoints", []),
                        "mcp_endpoints": data.get("mcp_endpoints", []),
                        "version": 1
                    }
            except Exception as e:
                print(f"BFAStorageManager: Error loading from local DB: {e}")
                return {"agent_endpoints": [], "mcp_endpoints": [], "version": 1}

    @staticmethod
    def save_registry(data: Dict[str, Any], max_retries: int = 5) -> bool:
        table_name = os.getenv("BFA_DYNAMODB_TABLE")
        if table_name:
            import boto3
            import time
            from botocore.exceptions import ClientError
            
            dynamodb = boto3.resource("dynamodb")
            table = dynamodb.Table(table_name)
            
            retries = 0
            backoff = 0.1
            
            while retries < max_retries:
                current_reg = BFAStorageManager.load_registry()
                current_version = current_reg.get("version", 1)
                
                updated_agent = list(set(current_reg["agent_endpoints"] + data.get("agent_endpoints", [])))
                updated_mcp = list(set(current_reg["mcp_endpoints"] + data.get("mcp_endpoints", [])))
                
                try:
                    table.put_item(
                        Item={
                            "registry_id": "default",
                            "agent_endpoints": updated_agent,
                            "mcp_endpoints": updated_mcp,
                            "version": current_version + 1
                        },
                        ConditionExpression="attribute_not_exists(version) OR version = :ver",
                        ExpressionAttributeValues={":ver": current_version}
                    )
                    print(f"BFAStorageManager: Successfully saved to DynamoDB (v{current_version + 1}).")
                    return True
                except ClientError as e:
                    if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                        retries += 1
                        print(f"BFAStorageManager: Concurrency conflict detected. Retry {retries}/{max_retries}...")
                        time.sleep(backoff)
                        backoff *= 2
                    else:
                        print(f"BFAStorageManager: DynamoDB ClientError: {e}")
                        return False
                except Exception as e:
                    print(f"BFAStorageManager: DynamoDB Error: {e}")
                    return False
            print("BFAStorageManager Error: Failed to save registry to DynamoDB due to lock contention.")
            return False
        else:
            try:
                db_path = os.getenv("BFA_REGISTRY_DB_PATH", REGISTRY_DB_PATH)
                if os.path.isdir(db_path):
                    db_path = os.path.join(db_path, "bfa_registry_db.json")
                elif os.path.dirname(db_path):
                    os.makedirs(os.path.dirname(db_path), exist_ok=True)
                file_data = {
                    "agent_endpoints": data.get("agent_endpoints", []),
                    "mcp_endpoints": data.get("mcp_endpoints", [])
                }
                with open(db_path, "w") as f:
                    json.dump(file_data, f, indent=2)
                return True
            except Exception as e:
                print(f"BFAStorageManager: Error saving to local DB: {e}")
                return False

def load_persisted_endpoints() -> Dict[str, List[str]]:
    """
    Load persisted endpoints using BFAStorageManager.
    """
    reg = BFAStorageManager.load_registry()
    return {
        "agent_endpoints": reg["agent_endpoints"],
        "mcp_endpoints": reg["mcp_endpoints"]
    }

def persist_endpoint(type_: str, url: str):
    """
    Save a registered endpoint dynamically using BFAStorageManager.
    """
    reg = BFAStorageManager.load_registry()
    key = "agent_endpoints" if type_ == "agent" else "mcp_endpoints"
    if url not in reg[key]:
        reg[key].append(url)
        BFAStorageManager.save_registry(reg)


def _generate_candidate_urls(url: str, node_id: Optional[str] = None) -> List[str]:
    """
    Generates intelligent fallback URLs for containerized environments (e.g. Docker bridge, host.docker.internal,
    or internal Docker container hostnames based on node_id).
    """
    import urllib.parse
    candidates = []
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return candidates

    host = parsed.hostname or ""
    port = parsed.port
    port_str = f":{port}" if port else ""
    scheme = parsed.scheme or "http"
    path = parsed.path or ""

    is_local_or_host = host in ("127.0.0.1", "localhost", "host.docker.internal") or host.startswith("172.")

    # 1. Docker bridge / host fallbacks
    if os.path.exists("/.dockerenv"):
        if host in ("127.0.0.1", "localhost"):
            candidates.append(f"{scheme}://host.docker.internal{port_str}{path}")
            candidates.append(f"{scheme}://172.17.0.1{port_str}{path}")
        elif host == "host.docker.internal":
            candidates.append(f"{scheme}://172.17.0.1{port_str}{path}")
            candidates.append(f"{scheme}://127.0.0.1{port_str}{path}")
    else:
        if host == "host.docker.internal":
            candidates.append(f"{scheme}://127.0.0.1{port_str}{path}")

    # 2. Dynamic container name candidates when in Docker network and node_id is known
    if is_local_or_host and node_id:
        clean_id = node_id.strip()
        names = [
            clean_id,
            clean_id.replace("_", "-"),
            clean_id.replace("-", "_"),
            f"unithos-{clean_id.replace('_', '-')}",
            f"unithos-{clean_id.replace('-', '_')}",
            f"unithos-agent-{clean_id.replace('_', '-')}",
            f"unithos-agente-{clean_id.replace('_', '-')}",
        ]
        if clean_id.startswith("agente-") or clean_id.startswith("agente_"):
            suffix = clean_id[7:]
            names.extend([
                f"unithos-agent-{suffix}",
                f"unithos-agente-{suffix}",
                f"unithos-agent-{suffix.replace('_', '-')}",
                f"agente_{suffix}",
                f"agente-{suffix}",
            ])
        if clean_id.endswith("_agent") or clean_id.endswith("-agent"):
            prefix = clean_id[:-6]
            names.extend([
                f"agente_{prefix}",
                f"agente-{prefix}",
                f"unithos-agent-{prefix}",
                f"unithos-agente-{prefix}",
                f"unithos-agent-{prefix.replace('_', '-')}",
            ])
        if "multimedia" in clean_id:
            names.extend(["agente_multimedia", "unithos-agent-multimedia", "unithos-multimedia-agent"])
        if "reservas" in clean_id:
            names.extend(["agente_reservas", "unithos-agent-reservas", "reservas_agent", "unithos-reservas-agent"])
        if "empleado" in clean_id:
            names.extend(["unithos-agent-empleado", "agente-empleado", "unithos-empleado-agent"])
        if "huesped" in clean_id or "atencion" in clean_id:
            names.extend(["unithos-agente-atencion-huesped", "agente-atencion-huesped", "unithos-atencion-huesped"])
        if "pms" in clean_id:
            names.extend(["unithos-pms-agent", "agente_gestion_pms", "unithos-gestion-pms"])
        if "engagement" in clean_id:
            names.extend(["unithos-agent-engagement"])

        seen = set()
        for name in names:
            if name and name not in seen and name != host:
                seen.add(name)
                candidates.append(f"{scheme}://{name}{port_str}{path}")

    unique_candidates = []
    seen_urls = {url}
    for c in candidates:
        if c not in seen_urls:
            seen_urls.add(c)
            unique_candidates.append(c)

    return unique_candidates


async def discover_agents(endpoints: List[str], node_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Query A2A endpoints to obtain card and skill registrations.
    """
    registry = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for url in endpoints:
            card = None
            working_url = url
            try:
                resolver = A2ACardResolver(
                    httpx_client=client,
                    base_url=url,
                )
                card = await resolver.get_agent_card()
            except Exception as e:
                alt_urls = _generate_candidate_urls(url, node_id)
                last_err = e
                for alt_url in alt_urls:
                    try:
                        resolver = A2ACardResolver(
                            httpx_client=client,
                            base_url=alt_url,
                        )
                        card = await resolver.get_agent_card()
                        if card:
                            working_url = alt_url
                            break
                    except Exception as e2:
                        last_err = e2
                if not card:
                    print(f"BFA Discovery: Error connecting to Agent at {url} (tried {alt_urls}): {last_err}")

            if card:
                for skill in card.skills:
                    registry[str(skill.id)] = {
                        "name": str(skill.name),
                        "description": str(skill.description),
                        "url": working_url,
                        "tags": list(skill.tags),
                        "examples": list(skill.examples),
                        "type": "agent",
                    }
    return registry


def _normalize_channels(raw_channels: Any) -> Optional[List[str]]:
    """Normalizes optional per-tool/per-capability channels into a non-empty list of strings."""
    if not raw_channels:
        return None
    if isinstance(raw_channels, str):
        items = [ch.strip() for ch in raw_channels.split(",") if ch.strip()]
    elif isinstance(raw_channels, (list, tuple, set)):
        items = [str(ch).strip() for ch in raw_channels if str(ch).strip()]
    else:
        return None
    return items or None


async def discover_tools(endpoints: List[str], node_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Query MCP endpoints to extract metadata schemas.
    """
    registry = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for url in endpoints:
            response = None
            working_url = url
            try:
                response = await client.get(f"{url}/tools")
            except Exception as e:
                alt_urls = _generate_candidate_urls(url, node_id)
                last_err = e
                for alt_url in alt_urls:
                    try:
                        response = await client.get(f"{alt_url}/tools")
                        if response.status_code == 200:
                            working_url = alt_url
                            break
                    except Exception as e2:
                        last_err = e2
                if response is None or response.status_code != 200:
                    print(f"BFA Discovery: Error connecting to MCP server at {url} (tried {alt_urls}): {last_err}")

            if response is not None and response.status_code == 200:
                try:
                    tools = response.json()
                    for tool in tools:
                        tool_name = tool.get("name")
                        annotations = tool.get("annotations", {})
                        tags = annotations.get("tags", [])
                        examples = annotations.get("examples", [])
                        tool_channels = _normalize_channels(tool.get("channels") or annotations.get("channels"))
                        
                        entry = {
                            "type": "tool",
                            "server_url": working_url,
                            "name": tool_name,
                            "description": tool.get("description", ""),
                            "input_schema": tool.get("inputSchema", {}),
                            "output_schema": tool.get("outputSchema") or tool.get("output_schema") or {},
                            "tags": tags,
                            "examples": examples,
                        }
                        if tool_channels:
                            entry["channels"] = tool_channels
                        registry[tool_name] = entry
                except Exception as e:
                    print(f"BFA Discovery: Error parsing MCP tools from {url}: {e}")
    return registry


def _compute_skills_hash(skills_dict: Dict[str, Any], channels: Optional[List[str]] = None, url: str = "") -> str:
    """Computes a deterministic hash of capability metadata to detect schema/description changes."""
    canonical = []
    for k in sorted(skills_dict.keys()):
        item = skills_dict[k]
        canonical.append({
            "id": k,
            "name": str(item.get("name", "")),
            "description": str(item.get("description", "")),
            "tags": sorted([str(t) for t in item.get("tags", [])]),
            "examples": sorted([str(e) for e in item.get("examples", [])]),
            "type": str(item.get("type", "agent")),
            "channels": sorted([str(c) for c in (item.get("channels") or channels or [])]),
            "url": str(item.get("url") or item.get("server_url") or url or ""),
            "input_schema": item.get("input_schema") or item.get("inputSchema") or {},
            "output_schema": item.get("output_schema") or item.get("outputSchema") or {}
        })
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()


async def prune_dead_endpoints():
    """
    Background health monitor for registered endpoints.
    - Respects passive heartbeats: skips pinging nodes that sent a heartbeat recently (< 90s).
    - Throttles concurrent pings using an asyncio.Semaphore(2) to prevent CPU/network spikes.
    - Uses 10.0s timeout per check.
    - Failure threshold: marks node as 'degraded' at 3 consecutive misses; only purges from FAISS after 10 consecutive misses.
    """
    if not hasattr(prune_dead_endpoints, '_fail_counts'):
        prune_dead_endpoints._fail_counts = {}
    
    active_pruning = os.getenv("BFA_ENABLE_ACTIVE_PRUNING", "false").lower() in ("true", "1")
    if not ROUTER or not getattr(CONFIG, "enable_active_pruning", True) or not active_pruning:
        return
        
    now = time.time()
    # If node has sent a heartbeat recently (< 90s), consider it healthy and reset failure count
    recent_heartbeat_urls = set()
    for node_id, data in list(REGISTERED_NODES.items()):
        if data.get("url") and (now - data.get("last_seen", 0)) < 90:
            recent_heartbeat_urls.add(data["url"])
            prune_dead_endpoints._fail_counts[data["url"]] = 0

    urls_to_check = set()
    for key, item in list(ROUTER.registry.items()):
        url = item.get("url") or item.get("server_url")
        if url and url not in recent_heartbeat_urls:
            urls_to_check.add(url)
            
    for node_id, data in list(REGISTERED_NODES.items()):
        if data.get("url") and data["url"] not in recent_heartbeat_urls:
            urls_to_check.add(data["url"])
            
    if not urls_to_check:
        return
        
    sem = asyncio.Semaphore(2)
    dead_urls = set()

    async def _ping_url(url: str, client: httpx.AsyncClient):
        async with sem:
            try:
                if os.path.exists("/.dockerenv"):
                    check_url = url.replace("127.0.0.1", "host.docker.internal").replace("localhost", "host.docker.internal")
                else:
                    check_url = url.replace("host.docker.internal", "127.0.0.1")
                is_mcp = False
                for item in ROUTER.registry.values():
                    if (item.get("server_url") == url or item.get("url") == url) and item.get("type") == "tool":
                        is_mcp = True
                        break
                
                if is_mcp:
                    res = await client.get(f"{check_url.rstrip('/')}/tools")
                    if res.status_code == 404:
                        res = await client.get(f"{check_url.rstrip('/')}/")
                else:
                    res = await client.get(f"{check_url.rstrip('/')}/.well-known/agent-card.json")
                    if res.status_code != 200:
                        res = await client.get(f"{check_url.rstrip('/')}/health")
                    if res.status_code != 200:
                        res = await client.get(f"{check_url.rstrip('/')}/")
                        
                if res.status_code >= 500:
                    prune_dead_endpoints._fail_counts[url] = prune_dead_endpoints._fail_counts.get(url, 0) + 1
                else:
                    prune_dead_endpoints._fail_counts[url] = 0
                    for nid, d in REGISTERED_NODES.items():
                        if d.get("url") == url and d.get("status") != "healthy":
                            d["status"] = "healthy"
            except Exception:
                prune_dead_endpoints._fail_counts[url] = prune_dead_endpoints._fail_counts.get(url, 0) + 1

    async with httpx.AsyncClient(timeout=10.0) as client:
        await asyncio.gather(*[_ping_url(u, client) for u in urls_to_check], return_exceptions=True)
    
    # Evaluate failure counts:
    for url, count in list(prune_dead_endpoints._fail_counts.items()):
        if count >= 3:
            for nid, d in REGISTERED_NODES.items():
                if d.get("url") == url and d.get("status") != "degraded":
                    d["status"] = "degraded"
                    add_system_log("HEALTH", nid, f"Endpoint '{url}' missed health checks ({count}/10). Status set to degraded.")
        if count >= 10:
            dead_urls.add(url)
                
    if dead_urls:
        removed_count = 0
        for dead_url in dead_urls:
            keys_to_remove = []
            for k, item in list(ROUTER.registry.items()):
                if item.get("url") == dead_url or item.get("server_url") == dead_url:
                    keys_to_remove.append(k)
            for k in keys_to_remove:
                if k in ROUTER.registry:
                    del ROUTER.registry[k]
                    removed_count += 1
                    
            nodes_to_remove = [nid for nid, d in REGISTERED_NODES.items() if d.get("url") == dead_url]
            for nid in nodes_to_remove:
                del REGISTERED_NODES[nid]
                
            # Remove from persisted DB
            reg = BFAStorageManager.load_registry()
            reg["agent_endpoints"] = [u for u in reg.get("agent_endpoints", []) if u != dead_url]
            reg["mcp_endpoints"] = [u for u in reg.get("mcp_endpoints", []) if u != dead_url]
            BFAStorageManager.save_registry(reg)
            
            add_system_log("DISCOVERY", dead_url, f"Endpoint '{dead_url}' is dead/unreachable after 10 consecutive failures. Automatically unindexed from FAISS.")
            prune_dead_endpoints._fail_counts.pop(dead_url, None)
            
        if removed_count > 0 and ROUTER:
            ROUTER.build_index()


async def health_monitor_loop():
    """Background task to monitor registered nodes without aggressive polling."""
    while True:
        try:
            active_pruning = os.getenv("BFA_ENABLE_ACTIVE_PRUNING", "false").lower() in ("true", "1")
            if active_pruning:
                await prune_dead_endpoints()
            await asyncio.sleep(45)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"Health monitor loop error: {e}")
            await asyncio.sleep(45)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global EMBEDDER, ROUTER
    
    # Print loaded environment variables and credentials for debugging
    def mask(val: str) -> str:
        if not val:
            return "<NOT SET>"
        if len(val) <= 10:
            return val[:3] + "..." + val[-2:]
        return val[:7] + "..." + val[-6:]

    print("\n================================================================================")
    print("=== [BFA GATEWAY STARTUP - ENVIRONMENT & CREDENTIALS DIAGNOSTIC] ===")
    print(f"🔹 OPENAI_API_KEY        : {mask(os.getenv('OPENAI_API_KEY'))}")
    print(f"🔹 GOOGLE_API_KEY        : {mask(os.getenv('GOOGLE_API_KEY'))}")
    print(f"🔹 TAVILY_API_KEY        : {mask(os.getenv('TAVILY_API_KEY'))}")
    print(f"🔹 LANGSMITH_API_KEY     : {mask(os.getenv('LANGSMITH_API_KEY'))}")
    print(f"🔹 LLM_PROVIDER          : {os.getenv('LLM_PROVIDER', '<NOT SET>')}")
    print(f"🔹 BFA_USE_MOCK_EMBEDDINGS: {os.getenv('BFA_USE_MOCK_EMBEDDINGS', 'false')}")
    print(f"🔹 BFA_USE_OPENAI_EMBEDDINGS: {os.getenv('BFA_USE_OPENAI_EMBEDDINGS', 'false')}")
    print(f"🔹 BFA_REGISTRY_DB_PATH  : {os.getenv('BFA_REGISTRY_DB_PATH', 'bfa_registry_db.json')}")
    print("================================================================================\n")

    # Initialize embedding driver
    if CONFIG.use_mock_embeddings:
        print("IRC-A Gateway: Using DummyEmbedder for fast offline testing.")
        EMBEDDER = DummyEmbedder()
    elif CONFIG.use_openai_embeddings:
        print("IRC-A Gateway: Using cloud OpenAIEmbedder (perfect for serverless/Lambda).")
        EMBEDDER = OpenAIEmbedder(api_key=CONFIG.openai_api_key)
    else:
        try:
            print(f"IRC-A Gateway: Initializing local model '{CONFIG.embedding_model}'...")
            EMBEDDER = LocalEmbedder(CONFIG.embedding_model)
        except Exception as e:
            print(f"IRC-A Gateway Warning: Could not load local model: {e}. Falling back to DummyEmbedder.")
            EMBEDDER = DummyEmbedder()
            
    ROUTER = BFASemanticRouter(EMBEDDER)
    
    # Load dynamically registered endpoints from database
    persisted = load_persisted_endpoints()
    
    # Combine static config endpoints and runtime persisted endpoints
    all_agents = list(set(CONFIG.agent_endpoints + persisted["agent_endpoints"]))
    all_mcps = list(set(CONFIG.mcp_endpoints + persisted["mcp_endpoints"]))
    
    # Perform agent/tool discovery
    print("IRC-A Gateway: Starting network discovery...")
    agents = await discover_agents(all_agents)
    tools = await discover_tools(all_mcps)
    
    # Assign default '#public' channels to statically loaded endpoints
    for skill_id in agents:
        agents[skill_id]["channels"] = ["#public"]
    for tool_name in tools:
        tools[tool_name].setdefault("channels", ["#public"])
        
    ROUTER.update_registry(agents)
    ROUTER.update_registry(tools)
    ROUTER.build_index()
    
    print(f"IRC-A Gateway: Discovery completed. Indexed {len(agents)} agents and {len(tools)} tools.")
    
    # Start background health monitor loop
    monitor_task = asyncio.create_task(health_monitor_loop())
    try:
        yield
    finally:
        monitor_task.cancel()


def create_gateway_app(config: BFAConfig = None) -> FastAPI:
    """
    FastAPI app factory for the BFA Gateway Server.
    """
    global CONFIG
    if config:
        CONFIG = config
        
    app = FastAPI(lifespan=lifespan)
    
    # Silence raw HTTP access logs unless explicitly requested via BFA_ACCESS_LOG=true
    if os.getenv("BFA_ACCESS_LOG", "false").lower() not in ("true", "1", "yes"):
        import logging
        logging.getLogger("uvicorn.access").disabled = True
    
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    
    @app.get("/health")
    @app.get("/healthz")
    async def gateway_health():
        """Standard container health check endpoint."""
        return {"status": "healthy", "service": "irc-a-gateway"}

    @app.get("/skills")
    async def get_skills():
        registry = {}
        if ROUTER:
            for k, item in ROUTER.registry.items():
                copied = dict(item)
                if not copied.get("channels"):
                    node_ref = copied.get("node_id") or k
                    copied["channels"] = REGISTERED_NODES.get(node_ref, {}).get("channels", ["#public"])
                registry[k] = copied
        for node_id, data in list(REGISTERED_NODES.items()):
            found = False
            for k, item in registry.items():
                if item.get("node_id") == node_id or k == node_id:
                    found = True
                    break
            if not found and (data.get("url") or data.get("description")):
                registry[node_id] = {
                    "name": data.get("name") or node_id,
                    "description": data.get("description") or "No description",
                    "url": data.get("url", f"http://{node_id}"),
                    "tags": [t for t in data.get("tags", []) if not str(t).startswith("#")],
                    "channels": data.get("channels", ["#public"]),
                    "examples": data.get("examples", []),
                    "type": "agent",
                    "node_id": node_id
                }
        return registry

    @app.get("/resolve")
    async def resolve(query: str, top_k: int = Query(3), threshold: Optional[float] = Query(None), prefer: Optional[str] = Query("agent"), exclude_node_id: Optional[str] = Query(None)):
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
        eff_threshold = threshold if threshold is not None else CONFIG.semantic_threshold
        return ROUTER.resolve(query, top_k=top_k, threshold=eff_threshold, prefer=prefer, exclude_node_id=exclude_node_id)

    @app.get("/resolve/agents")
    async def resolve_agents(query: str, top_k: int = Query(3), threshold: Optional[float] = Query(None), exclude_node_id: Optional[str] = Query(None)):
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
        eff_threshold = threshold if threshold is not None else CONFIG.semantic_threshold
        return ROUTER.resolve(query, top_k=top_k, threshold=eff_threshold, filter_type="agent", exclude_node_id=exclude_node_id)

    @app.get("/resolve/tools")
    async def resolve_tools(query: str, top_k: int = Query(3), threshold: Optional[float] = Query(None), exclude_node_id: Optional[str] = Query(None)):
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
        eff_threshold = threshold if threshold is not None else CONFIG.semantic_threshold
        return ROUTER.resolve(query, top_k=top_k, threshold=eff_threshold, filter_type="tool", exclude_node_id=exclude_node_id)

    @app.get("/public_key")
    def get_public_key():
        pem = GATEWAY_PUBLIC_KEY.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        )
        return {"public_key": pem.decode("utf-8")}

    @app.post("/report-tokens")
    async def report_tokens(payload: dict):
        """Allows active agents to report their LLM token usage for central dashboard tracking."""
        p = payload.get("prompt_tokens", 0)
        c = payload.get("completion_tokens", 0)
        AGGREGATED_TOKENS["prompt_tokens"] += p
        AGGREGATED_TOKENS["completion_tokens"] += c
        AGGREGATED_TOKENS["total_tokens"] += (p + c)
        return {"status": "success"}

    @app.get("/token-metrics")
    async def get_token_metrics():
        """Returns the aggregated token counts for visual playground cards."""
        return JSONResponse(AGGREGATED_TOKENS)

    @app.get("/gateway-logs")
    async def get_gateway_logs_api():
        """Returns the live trace logs for the dashboard panel."""
        return JSONResponse(SYSTEM_LOGS)

    @app.post("/gateway-logs")
    async def report_gateway_log(payload: dict):
        """Allows agents to report internal execution steps and conversational redirects."""
        add_system_log(
            event_type=payload.get("event_type", "EXECUTION"),
            source=payload.get("source", "Agent"),
            message=payload.get("message", ""),
            details=payload.get("details")
        )
        return {"status": "success"}

    @app.post("/gateway-logs/clear")
    async def clear_gateway_logs():
        """Clears all captured system trace logs."""
        SYSTEM_LOGS.clear()
        return {"status": "success"}

    @app.get("/logs")
    @app.get("/observability")
    async def gateway_observability(request: Request):
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            html_content = """
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>IRC-A Gateway - Observability & Traces</title>
                <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
                <style>
                    :root {
                        --bg-color: #0b0f19;
                        --panel-bg: #111827;
                        --accent-blue: #3b82f6;
                        --accent-purple: #8b5cf6;
                        --accent-green: #10b981;
                        --accent-red: #ef4444;
                        --accent-amber: #f59e0b;
                        --border-color: #1f2937;
                        --text-color: #f3f4f6;
                        --text-muted: #9ca3af;
                    }
                    * {
                        box-sizing: border-box;
                        margin: 0;
                        padding: 0;
                    }
                    body {
                        font-family: 'Outfit', sans-serif;
                        background-color: var(--bg-color);
                        color: var(--text-color);
                        min-height: 100vh;
                        display: flex;
                        flex-direction: column;
                    }
                    header {
                        display: flex;
                        justify-content: space-between;
                        align-items: center;
                        padding: 16px 40px;
                        border-bottom: 1px solid var(--border-color);
                        background: rgba(17, 24, 39, 0.95);
                        backdrop-filter: blur(8px);
                    }
                    .logo-area h1 {
                        font-size: 1.4rem;
                        font-weight: 800;
                        color: #ffffff;
                    }
                    .logo-area p {
                        font-size: 0.75rem;
                        color: var(--text-muted);
                    }
                    .nav-tabs {
                        display: flex;
                        gap: 12px;
                    }
                    .nav-tab {
                        padding: 8px 16px;
                        border-radius: 8px;
                        font-size: 0.85rem;
                        font-weight: 600;
                        color: var(--text-muted);
                        text-decoration: none;
                        transition: all 0.2s;
                        border: 1px solid transparent;
                    }
                    .nav-tab:hover {
                        color: #ffffff;
                        background: #1f2937;
                    }
                    .nav-tab.active {
                        color: #ffffff;
                        background: var(--accent-blue);
                        border-color: var(--accent-blue);
                    }
                    .container {
                        padding: 30px 40px;
                        display: flex;
                        flex-direction: column;
                        gap: 24px;
                        flex-grow: 1;
                    }
                    .stats-bar {
                        display: grid;
                        grid-template-columns: repeat(4, 1fr);
                        gap: 16px;
                    }
                    .stat-card {
                        background: var(--panel-bg);
                        border: 1px solid var(--border-color);
                        border-radius: 12px;
                        padding: 16px 20px;
                        display: flex;
                        flex-direction: column;
                        gap: 4px;
                    }
                    .stat-value {
                        font-size: 1.6rem;
                        font-weight: 800;
                    }
                    .stat-title {
                        font-size: 0.7rem;
                        text-transform: uppercase;
                        color: var(--text-muted);
                        font-weight: 700;
                        letter-spacing: 0.5px;
                    }
                    .toolbar {
                        background: var(--panel-bg);
                        border: 1px solid var(--border-color);
                        border-radius: 12px;
                        padding: 16px 20px;
                        display: flex;
                        justify-content: space-between;
                        align-items: center;
                        gap: 16px;
                    }
                    .search-box {
                        display: flex;
                        gap: 12px;
                        flex-grow: 1;
                    }
                    .input-search {
                        background: #0b0f19;
                        border: 1px solid var(--border-color);
                        color: #ffffff;
                        padding: 8px 14px;
                        border-radius: 8px;
                        font-family: 'Outfit', sans-serif;
                        font-size: 0.85rem;
                        flex-grow: 1;
                        max-width: 400px;
                    }
                    .input-search:focus {
                        outline: none;
                        border-color: var(--accent-blue);
                    }
                    .select-filter {
                        background: #0b0f19;
                        border: 1px solid var(--border-color);
                        color: #ffffff;
                        padding: 8px 14px;
                        border-radius: 8px;
                        font-family: 'Outfit', sans-serif;
                        font-size: 0.85rem;
                        cursor: pointer;
                    }
                    .btn {
                        padding: 8px 16px;
                        border-radius: 8px;
                        font-size: 0.85rem;
                        font-weight: 600;
                        cursor: pointer;
                        border: 1px solid var(--border-color);
                        background: #1f2937;
                        color: #ffffff;
                        transition: background 0.2s;
                    }
                    .btn:hover {
                        background: #374151;
                    }
                    .btn-danger {
                        background: rgba(239, 68, 68, 0.15);
                        color: #fca5a5;
                        border-color: rgba(239, 68, 68, 0.3);
                    }
                    .btn-danger:hover {
                        background: rgba(239, 68, 68, 0.25);
                    }
                    .logs-table-container {
                        background: var(--panel-bg);
                        border: 1px solid var(--border-color);
                        border-radius: 12px;
                        overflow: hidden;
                        flex-grow: 1;
                        display: flex;
                        flex-direction: column;
                    }
                    table {
                        width: 100%;
                        border-collapse: collapse;
                        font-family: 'JetBrains Mono', monospace;
                        font-size: 0.75rem;
                    }
                    th {
                        background: #0f172a;
                        text-align: left;
                        padding: 12px 16px;
                        font-weight: bold;
                        color: var(--text-muted);
                        border-bottom: 1px solid var(--border-color);
                    }
                    td {
                        padding: 12px 16px;
                        border-bottom: 1px solid #1f2937;
                        vertical-align: top;
                    }
                    tr:hover td {
                        background: rgba(31, 41, 55, 0.5);
                    }
                    .badge {
                        font-size: 0.65rem;
                        font-weight: bold;
                        padding: 3px 8px;
                        border-radius: 9999px;
                        text-transform: uppercase;
                        display: inline-block;
                    }
                    .badge-REGISTRATION { background: rgba(192, 132, 252, 0.15); color: #c084fc; border: 1px solid rgba(192, 132, 252, 0.3); }
                    .badge-DISCOVERY { background: rgba(96, 165, 250, 0.15); color: #60a5fa; border: 1px solid rgba(96, 165, 250, 0.3); }
                    .badge-EXECUTION { background: rgba(52, 211, 153, 0.15); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.3); }
                    .badge-ERROR { background: rgba(248, 113, 113, 0.15); color: #f87171; border: 1px solid rgba(248, 113, 113, 0.3); }
                    .badge-SYSTEM { background: rgba(245, 158, 11, 0.15); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.3); }

                    .details-pre {
                        background: #0b0f19;
                        border: 1px solid var(--border-color);
                        border-radius: 6px;
                        padding: 8px;
                        margin-top: 6px;
                        color: #a7f3d0;
                        font-size: 0.7rem;
                        white-space: pre-wrap;
                        max-height: 200px;
                        overflow-y: auto;
                    }
                </style>
            </head>
            <body>
                <header>
                    <div style="display: flex; align-items: center; gap: 24px;">
                        <div class="logo-area">
                            <h1>🔌 IRC-A Gateway</h1>
                            <p>Observability, Real-time Traces & Audit Logs</p>
                        </div>
                        <div class="nav-tabs">
                            <a href="/" class="nav-tab">🔌 Directory & Mesh</a>
                            <a href="/logs" class="nav-tab active">👁️ Observability & Traces</a>
                        </div>
                    </div>
                </header>

                <div class="container">
                    <!-- Stats Summary -->
                    <div class="stats-bar">
                        <div class="stat-card">
                            <div class="stat-value" id="stat-total" style="color: #ffffff;">0</div>
                            <div class="stat-title">Total Captured Traces</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="stat-execution" style="color: var(--accent-green);">0</div>
                            <div class="stat-title">Executions & P2P Redirects</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="stat-discovery" style="color: var(--accent-blue);">0</div>
                            <div class="stat-title">Semantic Discoveries</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="stat-errors" style="color: var(--accent-red);">0</div>
                            <div class="stat-title">Errors & Security Faults</div>
                        </div>
                    </div>

                    <!-- Toolbar -->
                    <div class="toolbar">
                        <div class="search-box">
                            <input type="text" id="search-input" class="input-search" placeholder="🔍 Search traces by node or message..." oninput="renderLogs()">
                            <select id="event-filter" class="select-filter" onchange="renderLogs()">
                                <option value="ALL">All Event Types</option>
                                <option value="EXECUTION">EXECUTION</option>
                                <option value="DISCOVERY">DISCOVERY</option>
                                <option value="REGISTRATION">REGISTRATION</option>
                                <option value="ERROR">ERROR</option>
                                <option value="SYSTEM">SYSTEM</option>
                            </select>
                        </div>
                        <div style="display: flex; gap: 8px;">
                            <button class="btn" id="btn-pause" onclick="togglePause()">⏸️ Pause Live</button>
                            <button class="btn btn-danger" onclick="clearLogs()">🗑️ Clear Logs</button>
                        </div>
                    </div>

                    <!-- Logs Table -->
                    <div class="logs-table-container">
                        <table>
                            <thead>
                                <tr>
                                    <th style="width: 100px;">Timestamp</th>
                                    <th style="width: 140px;">Event Type</th>
                                    <th style="width: 180px;">Source Node</th>
                                    <th>Message / Execution Trace</th>
                                </tr>
                            </thead>
                            <tbody id="logs-tbody">
                                <tr>
                                    <td colspan="4" style="text-align: center; color: var(--text-muted); padding: 40px;">No transaction logs recorded.</td>
                                </tr>
                            </tbody>
                        </table>
                    </div>
                </div>

                <script>
                    let allLogs = [];
                    let isPaused = false;

                    async function fetchLogs() {
                        if (isPaused) return;
                        try {
                            const res = await fetch("/gateway-logs");
                            if (!res.ok) return;
                            allLogs = await res.json();
                            updateStats();
                            renderLogs();
                        } catch(e) {
                            console.error("Failed to fetch logs", e);
                        }
                    }

                    function updateStats() {
                        document.getElementById("stat-total").textContent = allLogs.length;
                        document.getElementById("stat-execution").textContent = allLogs.filter(l => l.event_type === "EXECUTION").length;
                        document.getElementById("stat-discovery").textContent = allLogs.filter(l => l.event_type === "DISCOVERY").length;
                        document.getElementById("stat-errors").textContent = allLogs.filter(l => l.event_type === "ERROR").length;
                    }

                    function renderLogs() {
                        const tbody = document.getElementById("logs-tbody");
                        const searchTerm = document.getElementById("search-input").value.toLowerCase();
                        const filterEvent = document.getElementById("event-filter").value;

                        const filtered = allLogs.filter(log => {
                            const matchesFilter = (filterEvent === "ALL" || log.event_type === filterEvent);
                            const matchesSearch = !searchTerm || 
                                (log.source && log.source.toLowerCase().includes(searchTerm)) || 
                                (log.message && log.message.toLowerCase().includes(searchTerm));
                            return matchesFilter && matchesSearch;
                        }).reverse();

                        if (filtered.length === 0) {
                            tbody.innerHTML = '<tr><td colspan="4" style="text-align: center; color: var(--text-muted); padding: 40px;">No matching logs found.</td></tr>';
                            return;
                        }

                        tbody.innerHTML = filtered.map((log) => {
                            let detailsHtml = '';
                            if (log.details) {
                                const detailsStr = typeof log.details === 'object' ? JSON.stringify(log.details, null, 2) : log.details;
                                detailsHtml = `<div class="details-pre">${detailsStr}</div>`;
                            }
                            
                            return `
                                <tr>
                                    <td style="color: #6b7280;">${log.timestamp || ''}</td>
                                    <td><span class="badge badge-${log.event_type || 'SYSTEM'}">${log.event_type || 'INFO'}</span></td>
                                    <td style="font-weight: 600; color: #9ca3af;">${log.source || 'Gateway'}</td>
                                    <td>
                                        <div style="color: #f3f4f6;">${log.message || ''}</div>
                                        ${detailsHtml}
                                    </td>
                                </tr>
                            `;
                        }).join('');
                    }

                    function togglePause() {
                        isPaused = !isPaused;
                        const btn = document.getElementById("btn-pause");
                        btn.textContent = isPaused ? "▶️ Resume Live" : "⏸️ Pause Live";
                        btn.style.background = isPaused ? "rgba(245, 158, 11, 0.2)" : "#1f2937";
                    }

                    async function clearLogs() {
                        if (!confirm("Are you sure you want to clear all system trace logs?")) return;
                        try {
                            await fetch("/gateway-logs/clear", { method: "POST" });
                            allLogs = [];
                            updateStats();
                            renderLogs();
                        } catch(e) {
                            console.error("Failed to clear logs", e);
                        }
                    }

                    setInterval(fetchLogs, 1000);
                    fetchLogs();
                </script>
            </body>
            </html>
            """
            return HTMLResponse(content=html_content)
        else:
            return JSONResponse(SYSTEM_LOGS)

    @app.get("/")
    async def gateway_root(request: Request):
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            html_content = """
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>IRC-A Gateway</title>
                <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">
                <style>
                    :root {
                        --bg-color: #0b0f19;
                        --panel-bg: #111827;
                        --accent-blue: #3b82f6;
                        --accent-purple: #8b5cf6;
                        --accent-green: #10b981;
                        --border-color: #1f2937;
                        --text-color: #f3f4f6;
                        --text-muted: #9ca3af;
                    }
                    * {
                        box-sizing: border-box;
                        margin: 0;
                        padding: 0;
                    }
                    body {
                        font-family: 'Outfit', sans-serif;
                        background-color: var(--bg-color);
                        color: var(--text-color);
                        min-height: 100vh;
                        display: flex;
                        flex-direction: column;
                    }
                    header {
                        display: flex;
                        justify-content: space-between;
                        align-items: center;
                        padding: 16px 40px;
                        border-bottom: 1px solid var(--border-color);
                        background: rgba(17, 24, 39, 0.95);
                        backdrop-filter: blur(8px);
                    }
                    .logo-area h1 {
                        font-size: 1.4rem;
                        font-weight: 800;
                        color: #ffffff;
                    }
                    .logo-area p {
                        font-size: 0.75rem;
                        color: var(--text-muted);
                    }
                    .nav-tabs {
                        display: flex;
                        gap: 12px;
                    }
                    .nav-tab {
                        padding: 8px 16px;
                        border-radius: 8px;
                        font-size: 0.85rem;
                        font-weight: 600;
                        color: var(--text-muted);
                        text-decoration: none;
                        transition: all 0.2s;
                        border: 1px solid transparent;
                    }
                    .nav-tab:hover {
                        color: #ffffff;
                        background: #1f2937;
                    }
                    .nav-tab.active {
                        color: #ffffff;
                        background: var(--accent-blue);
                        border-color: var(--accent-blue);
                    }
                    .btn-refresh {
                        background: #1f2937;
                        border: 1px solid var(--border-color);
                        color: #ffffff;
                        padding: 8px 16px;
                        border-radius: 8px;
                        font-size: 0.85rem;
                        cursor: pointer;
                        display: flex;
                        align-items: center;
                        gap: 8px;
                        transition: background 0.2s;
                    }
                    .btn-refresh:hover {
                        background: #374151;
                    }
                    .main-layout {
                        display: grid;
                        grid-template-columns: 1fr 450px;
                        flex-grow: 1;
                    }
                    .content-area {
                        padding: 30px 40px;
                        display: flex;
                        flex-direction: column;
                        gap: 30px;
                    }
                    .sidebar {
                        background: #0f172a;
                        border-left: 1px solid var(--border-color);
                        padding: 30px;
                        display: flex;
                        flex-direction: column;
                    }
                    .grid-top {
                        display: grid;
                        grid-template-columns: 1.5fr 1fr;
                        gap: 24px;
                    }
                    .card {
                        background: var(--panel-bg);
                        border: 1px solid var(--border-color);
                        border-radius: 16px;
                        padding: 24px;
                        box-shadow: 0 4px 20px rgba(0,0,0,0.3);
                    }
                    .card h2 {
                        font-size: 1.1rem;
                        font-weight: 600;
                        margin-bottom: 16px;
                        display: flex;
                        align-items: center;
                        gap: 8px;
                    }
                    .card-desc {
                        font-size: 0.8rem;
                        color: var(--text-muted);
                        line-height: 1.5;
                        margin-bottom: 16px;
                    }
                    .stats-grid {
                        display: grid;
                        grid-template-columns: 1fr 1fr;
                        gap: 16px;
                        margin-bottom: 16px;
                    }
                    .stat-box {
                        background: #0f172a;
                        border: 1px solid var(--border-color);
                        padding: 16px;
                        border-radius: 12px;
                        text-align: center;
                    }
                    .stat-num {
                        font-size: 1.75rem;
                        font-weight: 800;
                    }
                    .stat-label {
                        font-size: 0.65rem;
                        text-transform: uppercase;
                        color: var(--text-muted);
                        font-weight: bold;
                        margin-top: 4px;
                        letter-spacing: 0.5px;
                    }
                    .details-box {
                        background: #0f172a;
                        border: 1px solid var(--border-color);
                        border-radius: 12px;
                        padding: 12px;
                        font-size: 0.75rem;
                        color: var(--text-muted);
                        display: flex;
                        flex-direction: column;
                        gap: 8px;
                    }
                    .details-row {
                        display: flex;
                        justify-content: space-between;
                    }
                    .grid-bottom {
                        display: grid;
                        grid-template-columns: 1fr 1fr;
                        gap: 24px;
                    }
                    .column-title {
                        font-size: 1.1rem;
                        font-weight: 600;
                        margin-bottom: 16px;
                        display: flex;
                        align-items: center;
                        gap: 8px;
                    }
                    .nodes-list {
                        display: flex;
                        flex-direction: column;
                        gap: 16px;
                    }
                    .node-card {
                        background: var(--panel-bg);
                        border: 1px solid var(--border-color);
                        border-radius: 16px;
                        padding: 20px;
                        box-shadow: 0 2px 10px rgba(0,0,0,0.2);
                    }
                    .node-header {
                        display: flex;
                        justify-content: space-between;
                        align-items: center;
                        margin-bottom: 8px;
                    }
                    .node-name {
                        font-weight: bold;
                        font-size: 0.95rem;
                    }
                    .node-badge {
                        font-size: 0.65rem;
                        font-weight: bold;
                        padding: 2px 8px;
                        border-radius: 9999px;
                        text-transform: uppercase;
                    }
                    .badge-agent {
                        background: rgba(59, 130, 246, 0.15);
                        color: #93c5fd;
                        border: 1px solid rgba(59, 130, 246, 0.3);
                    }
                    .badge-tool {
                        background: rgba(139, 92, 246, 0.15);
                        color: #c084fc;
                        border: 1px solid rgba(139, 92, 246, 0.3);
                    }
                    .node-desc {
                        font-size: 0.75rem;
                        color: var(--text-muted);
                        line-height: 1.5;
                        margin-bottom: 12px;
                    }
                    .node-tags {
                        display: flex;
                        flex-wrap: wrap;
                        gap: 4px;
                        margin-bottom: 12px;
                    }
                    .node-tag {
                        font-size: 0.65rem;
                        background: #0f172a;
                        color: var(--text-muted);
                        padding: 2px 6px;
                        border-radius: 4px;
                    }
                    .node-footer {
                        font-size: 0.65rem;
                        color: #4b5563;
                        border-top: 1px solid #1f2937;
                        padding-top: 8px;
                        display: flex;
                        justify-content: space-between;
                    }
                    .node-footer span {
                        font-family: 'JetBrains Mono', monospace;
                        color: var(--text-muted);
                    }
                    .sidebar h2 {
                        font-size: 1rem;
                        font-weight: 600;
                        margin-bottom: 16px;
                        display: flex;
                        align-items: center;
                        gap: 8px;
                    }
                    .curl-cmd {
                        background: #0b0f19;
                        border: 1px solid var(--border-color);
                        padding: 10px;
                        border-radius: 8px;
                        font-family: 'JetBrains Mono', monospace;
                        font-size: 0.7rem;
                        color: #e5e7eb;
                        overflow-x: auto;
                        margin-top: 6px;
                        user-select: all;
                    }
                    .reg-row {
                        display: flex;
                        gap: 8px;
                        margin-top: 6px;
                        align-items: center;
                    }
                    .reg-input {
                        background: #0b0f19;
                        border: 1px solid var(--border-color);
                        color: var(--text-color);
                        padding: 8px 10px;
                        border-radius: 8px;
                        font-family: 'JetBrains Mono', monospace;
                        font-size: 0.72rem;
                        flex: 1;
                        outline: none;
                        transition: border-color 0.2s;
                    }
                    .reg-input:focus {
                        border-color: var(--accent-blue);
                    }
                    .reg-input-channels {
                        max-width: 170px;
                    }
                    .btn-reg {
                        border: none;
                        color: #ffffff;
                        padding: 8px 14px;
                        border-radius: 8px;
                        font-size: 0.75rem;
                        font-weight: 700;
                        cursor: pointer;
                        white-space: nowrap;
                        transition: opacity 0.2s, transform 0.1s;
                    }
                    .btn-reg:hover {
                        opacity: 0.92;
                    }
                    .btn-reg:active {
                        transform: scale(0.98);
                    }
                    .btn-reg-agent {
                        background: var(--accent-blue);
                    }
                    .btn-reg-mcp {
                        background: var(--accent-purple);
                    }
                    .node-channels-row {
                        font-size: 0.72rem;
                        color: var(--text-muted);
                        margin-bottom: 10px;
                        display: flex;
                        align-items: center;
                        gap: 6px;
                        flex-wrap: wrap;
                    }
                    .channel-list-badge {
                        font-family: 'JetBrains Mono', monospace;
                        font-size: 0.7rem;
                        color: #93c5fd;
                        background: rgba(59, 130, 246, 0.12);
                        border: 1px solid rgba(59, 130, 246, 0.28);
                        padding: 2px 8px;
                        border-radius: 6px;
                    }
                    .node-params-row {
                        font-size: 0.72rem;
                        color: var(--text-muted);
                        margin-top: 8px;
                        display: flex;
                        align-items: center;
                        gap: 6px;
                        flex-wrap: wrap;
                    }
                    .params-list-badge {
                        font-family: 'JetBrains Mono', monospace;
                        font-size: 0.7rem;
                        color: #c4b5fd;
                        background: rgba(139, 92, 246, 0.14);
                        border: 1px solid rgba(139, 92, 246, 0.3);
                        padding: 2px 8px;
                        border-radius: 6px;
                    }
                    dialog.reg-modal {
                        background: #111827;
                        color: var(--text-color);
                        border: 1px solid #374151;
                        border-radius: 16px;
                        padding: 24px;
                        max-width: 640px;
                        width: 92%;
                        margin: auto;
                        box-shadow: 0 20px 50px rgba(0, 0, 0, 0.7);
                    }
                    dialog.reg-modal::backdrop {
                        background: rgba(0, 0, 0, 0.72);
                        backdrop-filter: blur(4px);
                    }
                    .no-nodes {
                        text-align: center;
                        padding: 30px;
                        color: var(--text-muted);
                        font-size: 0.8rem;
                        border: 1px dashed var(--border-color);
                        border-radius: 12px;
                    }
                </style>
            </head>
            <body>
                <header>
                    <div style="display: flex; align-items: center; gap: 24px;">
                        <div class="logo-area">
                            <h1>🔌 IRC-A Gateway</h1>
                            <p>Real-time Semantic Router & Directory for Financial Agents and MCP Microservices.</p>
                        </div>
                        <div class="nav-tabs">
                            <a href="/" class="nav-tab active">🔌 Directory & Mesh</a>
                            <a href="/logs" class="nav-tab">👁️ Observability & Traces</a>
                        </div>
                    </div>
                    <button class="btn-refresh" onclick="updateRegistry()">
                        <span>🔄</span> Refresh Directory
                    </button>
                </header>

                <div class="main-layout">
                    <div class="content-area">
                        <!-- Top Section -->
                        <div class="grid-top">
                            <!-- Programmatic cURL Info + Interactive Registration -->
                            <div class="card">
                                <h2><span>💻</span> Programmatic Service Registry (cURL)</h2>
                                <p class="card-desc">To dynamically register a new agent or MCP server, enter its endpoint below or send a POST request to the Gateway. Indexing in the FAISS semantic pool is executed instantly in hot-connect mode.</p>
                                
                                <div style="display: flex; flex-direction: column; gap: 16px;">
                                    <div>
                                        <span style="font-size: 0.75rem; font-weight: 600; color: var(--accent-blue);">Register an Agent (A2A):</span>
                                        <div class="reg-row">
                                            <input type="text" id="reg-agent-url" class="reg-input" placeholder="http://127.0.0.1:8104" value="http://127.0.0.1:8104" oninput="syncCurlPreview('agent')" />
                                            <input type="text" id="reg-agent-channels" class="reg-input reg-input-channels" placeholder="#public,#content" value="#content" oninput="syncCurlPreview('agent')" />
                                            <button type="button" class="btn-reg btn-reg-agent" onclick="openRegisterPrompt('agent')">Register Agent</button>
                                        </div>
                                        <div class="curl-cmd" id="curl-agent-preview">curl -X POST "http://127.0.0.1:8000/register/agent?url=http://127.0.0.1:8104&channels=%23content"</div>
                                    </div>
                                    <div>
                                        <span style="font-size: 0.75rem; font-weight: 600; color: var(--accent-purple);">Register an MCP Server:</span>
                                        <div class="reg-row">
                                            <input type="text" id="reg-mcp-url" class="reg-input" placeholder="http://127.0.0.1:8102" value="http://127.0.0.1:8102" oninput="syncCurlPreview('mcp')" />
                                            <input type="text" id="reg-mcp-channels" class="reg-input reg-input-channels" placeholder="#public,#content" value="#content" oninput="syncCurlPreview('mcp')" />
                                            <button type="button" class="btn-reg btn-reg-mcp" onclick="openRegisterPrompt('mcp')">Register MCP</button>
                                        </div>
                                        <div class="curl-cmd" id="curl-mcp-preview">curl -X POST "http://127.0.0.1:8000/register/mcp?url=http://127.0.0.1:8102&channels=%23content"</div>
                                    </div>
                                    <div id="reg-status-banner" style="display: none; font-size: 0.75rem; padding: 10px 12px; border-radius: 8px; font-family: 'JetBrains Mono', monospace;"></div>
                                </div>
                            </div>

                            <!-- Server Metrics -->
                            <div class="card">
                                <h2>📊 Server Metrics</h2>
                                <div class="stats-grid">
                                    <div class="stat-box">
                                        <div class="stat-num" id="stat-agents-count" style="color: var(--accent-blue);">0</div>
                                        <div class="stat-label">Active Agents</div>
                                    </div>
                                    <div class="stat-box">
                                        <div class="stat-num" id="stat-tools-count" style="color: var(--accent-purple);">0</div>
                                        <div class="stat-label">Indexed Tools</div>
                                    </div>
                                </div>
                                <div class="details-box">
                                    <div class="details-row">
                                        <span>Semantic Router:</span>
                                        <span style="color: var(--accent-green); font-weight: 600;">FAISS CPU</span>
                                    </div>
                                    <div class="details-row">
                                        <span>Node Status:</span>
                                        <span style="color: var(--accent-green); font-weight: 600;">ONLINE</span>
                                    </div>
                                </div>
                            </div>
                        </div>

                        <!-- Langsmith Token Metrics Row -->
                        <div class="card" style="background: rgba(59, 130, 246, 0.05); border: 1px solid rgba(59, 130, 246, 0.2);">
                            <h2 style="color: var(--accent-blue);">📊 Langsmith Token Metrics Tracker (Centralized)</h2>
                            <p class="card-desc">Monitors aggregate LLM prompt, completion, and total session tokens consumed across all P2P and A2A executions routed through the BFA network.</p>
                            <div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; text-align: center; margin-top: 10px;">
                                <div style="background: #0f172a; padding: 15px; border-radius: 12px; border: 1px solid var(--border-color);">
                                    <div style="font-size: 0.75rem; color: var(--text-muted); text-transform: uppercase; font-weight: 600;">Prompt Tokens</div>
                                    <div id="metric-prompt" style="font-size: 1.8rem; font-weight: 800; color: var(--text-color); margin-top: 6px;">0</div>
                                </div>
                                <div style="background: #0f172a; padding: 15px; border-radius: 12px; border: 1px solid var(--border-color);">
                                    <div style="font-size: 0.75rem; color: var(--text-muted); text-transform: uppercase; font-weight: 600;">Completion Tokens</div>
                                    <div id="metric-completion" style="font-size: 1.8rem; font-weight: 800; color: var(--text-color); margin-top: 6px;">0</div>
                                </div>
                                <div style="background: #0f172a; padding: 15px; border-radius: 12px; border: 1px solid var(--border-color);">
                                    <div style="font-size: 0.75rem; color: var(--text-muted); text-transform: uppercase; font-weight: 600;">Total Tokens</div>
                                    <div id="metric-total" style="font-size: 1.8rem; font-weight: 800; color: var(--accent-purple); margin-top: 6px;">0</div>
                                </div>
                            </div>
                        </div>

                        <!-- Bottom Section: Lists -->
                        <div class="grid-bottom">
                            <!-- Connected Agents -->
                            <div>
                                <div class="column-title">🤖 Connected Agents (<span id="title-agents-count">0</span>)</div>
                                <div class="nodes-list" id="agents-list-container">
                                    <div class="no-nodes">No dynamic agents registered.</div>
                                </div>
                            </div>

                            <!-- Connected Tools -->
                            <div>
                                <div class="column-title">🛠️ Indexed MCP Tools (<span id="title-tools-count">0</span>)</div>
                                <div class="nodes-list" id="tools-list-container">
                                    <div class="no-nodes">No dynamic MCP servers registered.</div>
                                </div>
                            </div>
                        </div>
                    </div>

                    <!-- Sidebar Live Transaction Logs -->
                    <div class="sidebar" style="width: 450px; display: flex; flex-direction: column;">
                        <h2>📜 Live Transaction Logs</h2>
                        <p style="font-size: 0.75rem; color: var(--text-muted); margin-bottom: 12px;">Trace of active requests, P2P redirects, registrations, and responses.</p>
                        <div id="logs-container" style="flex-grow: 1; overflow-y: auto; background: #0b0f19; border: 1px solid var(--border-color); border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 8px; font-family: 'JetBrains Mono', monospace; font-size: 0.7rem;">
                            <div style="color: var(--text-muted); text-align: center; padding-top: 20px;">No logs captured yet.</div>
                        </div>
                    </div>
                </div>

                <!-- Confirmation Modal for Registration -->
                <dialog id="register-confirm-modal" class="reg-modal">
                    <h3 id="modal-reg-title" style="font-size: 1.05rem; font-weight: 700; margin-bottom: 8px; color: #ffffff;">Confirm Service Registration</h3>
                    <p style="font-size: 0.8rem; color: var(--text-muted); line-height: 1.5; margin-bottom: 12px;">
                        The complete cURL command has been generated below. Would you like to execute the registration directly now, or copy it to run manually in your console?
                    </p>
                    <div id="modal-curl-command" class="curl-cmd" style="padding: 12px; font-size: 0.75rem; margin-bottom: 18px;"></div>
                    <div style="display: flex; gap: 10px; justify-content: flex-end; flex-wrap: wrap;">
                        <button type="button" class="btn-refresh" onclick="closeRegisterModal()">Cancel</button>
                        <button type="button" class="btn-refresh" style="border-color: var(--accent-purple); color: #c4b5fd;" onclick="copyCurlForManual()">📋 Run Manually (Copy cURL)</button>
                        <button type="button" id="modal-exec-btn" class="btn-reg btn-reg-agent" onclick="executePendingRegistration()">⚡ Execute Now</button>
                    </div>
                </dialog>

                <script>
                    let pendingRegRequest = null;

                    function buildRegistrationDetails(type) {
                        const isAgent = type === 'agent';
                        const urlInput = document.getElementById(isAgent ? 'reg-agent-url' : 'reg-mcp-url');
                        const chInput = document.getElementById(isAgent ? 'reg-agent-channels' : 'reg-mcp-channels');
                        const rawUrl = (urlInput.value || '').trim() || (isAgent ? 'http://127.0.0.1:8104' : 'http://127.0.0.1:8102');
                        const rawChannels = (chInput.value || '').trim() || '#public';
                        const normalizedChannels = rawChannels.split(',').map(c => {
                            const s = c.trim();
                            if (!s) return '';
                            return s.startsWith('#') ? s : '#' + s;
                        }).filter(Boolean).join(',') || '#public';

                        const encodedChannels = normalizedChannels.replace(/#/g, '%23');
                        const baseOrigin = window.location.origin || 'http://127.0.0.1:8000';
                        const endpointPath = isAgent ? '/register/agent' : '/register/mcp';
                        const fullApiUrl = `${endpointPath}?url=${encodeURIComponent(rawUrl)}&channels=${encodeURIComponent(normalizedChannels)}`;
                        const curlCmd = `curl -X POST "${baseOrigin}${endpointPath}?url=${rawUrl}&channels=${encodedChannels}"`;
                        return { type, rawUrl, normalizedChannels, fullApiUrl, curlCmd };
                    }

                    function syncCurlPreview(type) {
                        const details = buildRegistrationDetails(type);
                        const previewEl = document.getElementById(type === 'agent' ? 'curl-agent-preview' : 'curl-mcp-preview');
                        if (previewEl) {
                            previewEl.textContent = details.curlCmd;
                        }
                    }

                    function showRegStatus(message, isError = false) {
                        const banner = document.getElementById('reg-status-banner');
                        if (!banner) return;
                        banner.style.display = 'block';
                        banner.style.background = isError ? 'rgba(239, 68, 68, 0.12)' : 'rgba(16, 185, 129, 0.12)';
                        banner.style.border = isError ? '1px solid rgba(239, 68, 68, 0.35)' : '1px solid rgba(16, 185, 129, 0.35)';
                        banner.style.color = isError ? '#fca5a5' : '#6ee7b7';
                        banner.textContent = message;
                    }

                    function openRegisterPrompt(type) {
                        syncCurlPreview(type);
                        pendingRegRequest = buildRegistrationDetails(type);
                        const modal = document.getElementById('register-confirm-modal');
                        const titleEl = document.getElementById('modal-reg-title');
                        const curlEl = document.getElementById('modal-curl-command');
                        const execBtn = document.getElementById('modal-exec-btn');

                        titleEl.textContent = type === 'agent' ? '🤖 Register A2A Agent' : '🛠️ Register MCP Server';
                        curlEl.textContent = pendingRegRequest.curlCmd;
                        execBtn.className = type === 'agent' ? 'btn-reg btn-reg-agent' : 'btn-reg btn-reg-mcp';

                        if (modal && typeof modal.showModal === 'function') {
                            modal.showModal();
                        }
                    }

                    function closeRegisterModal() {
                        const modal = document.getElementById('register-confirm-modal');
                        if (modal && typeof modal.close === 'function') {
                            modal.close();
                        }
                    }

                    async function copyCurlForManual() {
                        if (!pendingRegRequest) return;
                        try {
                            await navigator.clipboard.writeText(pendingRegRequest.curlCmd);
                            showRegStatus('📋 cURL command copied to clipboard. You can now paste and run it manually in your console.', false);
                        } catch (e) {
                            showRegStatus('📋 Ready for manual execution. Copy the cURL command shown above and run it in your console.', false);
                        }
                        closeRegisterModal();
                    }

                    async function executePendingRegistration() {
                        if (!pendingRegRequest) return;
                        const req = pendingRegRequest;
                        closeRegisterModal();
                        showRegStatus(`⏳ Registering ${req.type.toUpperCase()} at ${req.rawUrl}...`, false);
                        try {
                            try {
                                await fetch('/register/disconnect', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({ node_id: req.rawUrl })
                                });
                            } catch (_) {}
                            const res = await fetch(req.fullApiUrl, { method: 'POST' });
                            const data = await res.json();
                            if (res.ok) {
                                showRegStatus(`✅ ${data.message || 'Successfully registered!'}`, false);
                                updateRegistry();
                                updateLogs();
                            } else {
                                showRegStatus(`❌ Registration failed (${res.status}): ${data.detail || JSON.stringify(data)}`, true);
                            }
                        } catch (err) {
                            showRegStatus(`❌ Network error executing registration: ${err.message}`, true);
                        }
                    }

                    async function updateTokenMetrics() {
                        try {
                            const res = await fetch("/token-metrics");
                            if (!res.ok) return;
                            const data = await res.json();
                            
                            document.getElementById("metric-prompt").textContent = data.prompt_tokens.toLocaleString();
                            document.getElementById("metric-completion").textContent = data.completion_tokens.toLocaleString();
                            document.getElementById("metric-total").textContent = data.total_tokens.toLocaleString();
                        } catch(e) {
                            console.error("Failed to fetch token metrics", e);
                        }
                    }

                    async function updateRegistry() {
                        try {
                            const res = await fetch("/skills");
                            if (!res.ok) return;
                            const skills = await res.json();
                            
                            const agentsContainer = document.getElementById("agents-list-container");
                            const toolsContainer = document.getElementById("tools-list-container");
                            
                            const items = Object.entries(skills);
                            const agents = items.filter(([_, item]) => item.type === "agent");
                            const tools = items.filter(([_, item]) => item.type === "tool");
                            
                            // Update counts
                            document.getElementById("stat-agents-count").textContent = agents.length;
                            document.getElementById("title-agents-count").textContent = agents.length;
                            document.getElementById("stat-tools-count").textContent = tools.length;
                            document.getElementById("title-tools-count").textContent = tools.length;
                            
                            // Render agents
                            if (agents.length === 0) {
                                agentsContainer.innerHTML = '<div class="no-nodes">No dynamic agents registered.</div>';
                            } else {
                                agentsContainer.innerHTML = agents.map(([id, item]) => {
                                    const rawChannels = (item.channels && item.channels.length > 0) ? item.channels : ['#public'];
                                    const formattedChannels = rawChannels.map(c => String(c).startsWith('#') ? c : `#${c}`).join(', ');
                                    const channelSet = new Set(rawChannels.map(c => String(c).replace(/^#+/, '').toLowerCase()));
                                    const cleanTags = (item.tags || [])
                                        .map(t => String(t).replace(/^#+/, '').trim())
                                        .filter(t => t.length > 0 && !channelSet.has(t.toLowerCase()));

                                    return `
                                        <div class="node-card">
                                            <div class="node-header">
                                                <div class="node-name">${item.name}</div>
                                                <span class="node-badge badge-agent">A2A Agent</span>
                                            </div>
                                            <div class="node-desc">${item.description || 'No description'}</div>
                                            ${cleanTags.length > 0 ? `
                                                <div class="node-tags">
                                                    ${cleanTags.map(t => `<span class="node-tag">#${t}</span>`).join('')}
                                                </div>
                                            ` : ''}
                                            <div class="node-channels-row">
                                                registered at <span class="channel-list-badge">[${formattedChannels}]</span>
                                            </div>
                                            <div class="node-footer">
                                                ENDPOINT: <span>${item.url}</span>
                                            </div>
                                        </div>
                                    `;
                                }).join('');
                            }
                            
                            // Render tools grouped by MCP Server / Node
                            if (tools.length === 0) {
                                toolsContainer.innerHTML = '<div class="no-nodes">No dynamic MCP servers registered.</div>';
                            } else {
                                const mcpServers = {};
                                tools.forEach(([name, item]) => {
                                    const serverUrl = item.server_url || item.url || "http://unknown-mcp-server";
                                    const nodeId = item.node_id || serverUrl;
                                    
                                    if (!mcpServers[nodeId]) {
                                        mcpServers[nodeId] = {
                                            node_id: nodeId,
                                            url: serverUrl,
                                            channels: item.channels || ["#public"],
                                            tools: []
                                        };
                                    }
                                    mcpServers[nodeId].tools.push([name, item]);
                                });
                                
                                toolsContainer.innerHTML = Object.values(mcpServers).map(server => {
                                    const srvChannels = (server.channels && server.channels.length > 0)
                                        ? server.channels.map(c => String(c).startsWith('#') ? c : `#${c}`).join(', ')
                                        : '#public';

                                    return `
                                        <div class="mcp-server-group" style="background: rgba(15, 23, 42, 0.6); border: 1px solid rgba(99, 102, 241, 0.3); border-radius: 12px; padding: 16px; margin-bottom: 20px;">
                                            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); padding-bottom: 10px;">
                                                <div>
                                                    <div style="font-size: 0.95rem; font-weight: 700; color: #60a5fa; font-family: 'Outfit', sans-serif; display: flex; align-items: center; gap: 8px;">
                                                        <span>🖥️ ${server.node_id}</span>
                                                    </div>
                                                    <div style="font-size: 0.75rem; color: #94a3b8; margin-top: 4px; display: flex; flex-wrap: wrap; gap: 10px; align-items: center;">
                                                        <div>ENDPOINT: <span style="font-family: 'JetBrains Mono', monospace; color: #cbd5e1;">${server.url}</span></div>
                                                        <span style="color: #475569;">•</span>
                                                        <div>registered at <span class="channel-list-badge">[${srvChannels}]</span></div>
                                                    </div>
                                                </div>
                                                <div style="display: flex; gap: 6px; align-items: center;">
                                                    <span class="node-badge" style="background: rgba(99, 102, 241, 0.2); color: #818cf8; border: 1px solid rgba(99, 102, 241, 0.4);">
                                                        ${server.tools.length} ${server.tools.length === 1 ? 'Tool' : 'Tools'}
                                                    </span>
                                                </div>
                                            </div>
                                            
                                            <div class="mcp-tools-list" style="display: flex; flex-direction: column; gap: 12px;">
                                                ${server.tools.map(([name, item]) => {
                                                    const schemaProps = (item.input_schema && item.input_schema.properties)
                                                        ? Object.keys(item.input_schema.properties).filter(p => p !== 'delegated_token')
                                                        : [];
                                                    const tagParams = (item.tags || [])
                                                        .map(t => String(t).replace(/^#+/, '').trim())
                                                        .filter(Boolean);
                                                    const combinedParams = Array.from(new Set([...schemaProps, ...tagParams]));

                                                    return `
                                                        <div class="node-card" style="background: rgba(30, 41, 59, 0.5); border: 1px solid rgba(255, 255, 255, 0.08); margin: 0;">
                                                            <div class="node-header">
                                                                <div class="node-name" style="font-family: 'JetBrains Mono', monospace; color: #f8fafc;">${name}</div>
                                                                <span class="node-badge badge-tool">MCP TOOL</span>
                                                            </div>
                                                            <div class="node-desc">${item.description || 'No description'}</div>
                                                            ${combinedParams.length > 0 ? `
                                                                <div class="node-params-row">
                                                                    params <span class="params-list-badge">[${combinedParams.join(', ')}]</span>
                                                                </div>
                                                            ` : ''}
                                                        </div>
                                                    `;
                                                }).join('')}
                                            </div>
                                        </div>
                                    `;
                                }).join('');
                            }
                            
                        } catch(e) {
                            console.error("Failed to fetch registry skills", e);
                        }
                    }

                    async function updateLogs() {
                        try {
                            const res = await fetch("/gateway-logs");
                            if (!res.ok) return;
                            const logs = await res.json();
                            const container = document.getElementById("logs-container");
                            
                            if (logs.length === 0) {
                                container.innerHTML = '<div style="color: var(--text-muted); text-align: center; padding-top: 20px;">No logs captured yet.</div>';
                                return;
                            }
                            
                            container.innerHTML = logs.map(log => {
                                let color = "#e5e7eb";
                                if (log.event_type === "REGISTRATION") color = "#c084fc";
                                else if (log.event_type === "DISCOVERY") color = "#60a5fa";
                                else if (log.event_type === "EXECUTION") color = "#34d399";
                                else if (log.event_type === "ERROR") color = "#f87171";
                                
                                return `
                                    <div style="border-bottom: 1px solid #1f2937; padding-bottom: 6px; margin-bottom: 4px; line-height: 1.4;">
                                        <span style="color: #6b7280; font-size: 0.65rem;">[${log.timestamp}]</span>
                                        <span style="color: ${color}; font-weight: bold; font-size: 0.65rem;">[${log.event_type}]</span>
                                        <span style="color: #9ca3af; font-weight: 600;">${log.source}:</span>
                                        <span style="color: #f3f4f6;">${log.message}</span>
                                    </div>
                                `;
                            }).reverse().join(''); // Show newest logs at top
                        } catch(e) {
                            console.error("Failed to fetch logs", e);
                        }
                    }
                    
                    // Set up polling intervals
                    setInterval(updateRegistry, 1000);
                    setInterval(updateTokenMetrics, 1000);
                    setInterval(updateLogs, 1000);
                    
                    // Initial loads
                    updateRegistry();
                    updateTokenMetrics();
                    updateLogs();
                </script>
            </body>
            </html>
            """
            return HTMLResponse(content=html_content)

        persisted = load_persisted_endpoints()
        return {
            "status": "ok", 
            "registry_size": len(ROUTER.registry) if ROUTER else 0,
            "static_agent_endpoints": CONFIG.agent_endpoints,
            "static_mcp_endpoints": CONFIG.mcp_endpoints,
            "dynamic_agent_endpoints": persisted["agent_endpoints"],
            "dynamic_mcp_endpoints": persisted["mcp_endpoints"]
        }

    @app.post("/heartbeat")
    async def heartbeat(payload: Dict[str, Any]):
        """
        Passive heartbeat endpoint for agents and MCP servers.
        Updates last_seen and health status in-memory with near-zero CPU footprint.
        """
        node_id = payload.get("node_id")
        if not node_id:
            raise HTTPException(status_code=400, detail="Missing node_id")

        session_token = payload.get("session_token")
        if session_token and str(session_token).startswith("v4.public."):
            try:
                claims = verify_paseto_v4_public(session_token, GATEWAY_PUBLIC_KEY)
                if claims.get("sub") != node_id:
                    raise HTTPException(status_code=403, detail="Session token subject mismatch")
            except Exception:
                raise HTTPException(status_code=401, detail="Invalid session token in heartbeat")

        now = time.time()
        if node_id in REGISTERED_NODES:
            REGISTERED_NODES[node_id]["last_seen"] = now
            REGISTERED_NODES[node_id]["status"] = "healthy"
            url = REGISTERED_NODES[node_id].get("url")
            if url and hasattr(prune_dead_endpoints, "_fail_counts"):
                prune_dead_endpoints._fail_counts[url] = 0
        else:
            REGISTERED_NODES[node_id] = {
                "last_seen": now,
                "status": "healthy"
            }

        return {"status": "ok", "node_id": node_id, "timestamp": now}

    @app.post("/register/init")
    def register_init(payload: Dict[str, Any]):
        node_id = payload.get("node_id")
        channels = payload.get("channels", ["#public"])
        prompt_hash = payload.get("prompt_hash")
        if not node_id:
            raise HTTPException(status_code=400, detail="Missing node_id")
            
        challenge_bytes = secrets.token_hex(32)
        CHALLENGES[node_id] = challenge_bytes
        existing_info = REGISTERED_NODES.get(node_id, {})
        REGISTERED_NODES[node_id] = {
            **existing_info,
            "channels": channels,
            "public_key": existing_info.get("public_key"),
            "prompt_hash": prompt_hash or existing_info.get("prompt_hash"),
            "name": payload.get("name") or existing_info.get("name"),
            "description": payload.get("description") or existing_info.get("description"),
            "tags": payload.get("tags") or existing_info.get("tags", []),
            "examples": payload.get("examples") or existing_info.get("examples", []),
            "status": "healthy",
            "last_seen": time.time(),
        }
        add_system_log("REGISTRATION", node_id, "Initiated challenge-response handshake.")
        return {"challenge_bytes": challenge_bytes}

    @app.post("/register/verify")
    def register_verify(payload: Dict[str, Any]):
        node_id = payload.get("node_id")
        signature_hex = payload.get("signature")
        public_key_pem = payload.get("public_key")
        prompt_hash = payload.get("prompt_hash")
        
        if not node_id or not signature_hex or not public_key_pem:
            raise HTTPException(status_code=400, detail="Missing required parameters")
            
        challenge = CHALLENGES.get(node_id)
        if not challenge:
            raise HTTPException(status_code=400, detail="No active challenge for this node_id")
            
        try:
            pubkey = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
            sig_bytes = bytes.fromhex(signature_hex)
            pubkey.verify(
                sig_bytes,
                challenge.encode("utf-8")
            )
        except InvalidSignature:
            add_system_log("ERROR", node_id, "Handshake validation failed: Invalid cryptographic signature.")
            raise HTTPException(status_code=401, detail="Invalid cryptographic signature")
        except Exception as e:
            add_system_log("ERROR", node_id, f"Handshake validation failed with exception: {e}")
            raise HTTPException(status_code=400, detail=f"Failed to verify signature: {e}")
            
        REGISTERED_NODES[node_id]["public_key"] = pubkey
        REGISTERED_NODES[node_id]["status"] = "healthy"
        REGISTERED_NODES[node_id]["last_seen"] = time.time()
        if prompt_hash:
            REGISTERED_NODES[node_id]["prompt_hash"] = prompt_hash
        del CHALLENGES[node_id]
        
        expiry = int(time.time()) + 3600
        session_token = sign_paseto_v4_public(
            {
                "sub": node_id,
                "channels": REGISTERED_NODES[node_id]["channels"],
                "exp": expiry
            },
            GATEWAY_PRIVATE_KEY
        )
        
        add_system_log("REGISTRATION", node_id, "Handshake verified. Session token generated successfully.")
        return {"session_token": session_token, "expiry": expiry}

    def _normalize_local_url(u: str) -> str:
        if not u:
            return ""
        norm = str(u).strip().rstrip("/")
        for host in ("http://localhost", "http://host.docker.internal"):
            if norm.startswith(host):
                norm = "http://127.0.0.1" + norm[len(host):]
        for host in ("https://localhost", "https://host.docker.internal"):
            if norm.startswith(host):
                norm = "https://127.0.0.1" + norm[len(host):]
        return norm

    def _remove_persisted_endpoint(url_to_remove: str):
        if not url_to_remove:
            return
        try:
            reg = BFAStorageManager.load_registry()
            changed = False
            for k in ("agent_endpoints", "mcp_endpoints"):
                if url_to_remove in reg.get(k, []):
                    reg[k].remove(url_to_remove)
                    changed = True
            if changed:
                BFAStorageManager.save_registry(reg)
        except Exception:
            pass

    @app.post("/register/disconnect")
    def register_disconnect(payload: Dict[str, Any]):
        """
        Unregisters/disconnects a node from the Gateway registry and rebuilds the FAISS index.
        """
        node_id = payload.get("node_id") or payload.get("url")
        if not node_id:
            raise HTTPException(status_code=400, detail="Missing node_id")
            
        norm_target = _normalize_local_url(node_id)
        matched_node_ids = {node_id}

        # 1. Remove from registered nodes list (matching node_id or normalized URL)
        for reg_id, reg_info in list(REGISTERED_NODES.items()):
            reg_url = reg_info.get("url") or ""
            if reg_id == node_id or reg_url == node_id or (norm_target and reg_url and _normalize_local_url(reg_url) == norm_target):
                matched_node_ids.add(reg_id)
                if reg_url:
                    _remove_persisted_endpoint(reg_url)
                del REGISTERED_NODES[reg_id]
            
        # 2. Remove associated capabilities from semantic search registry
        keys_to_remove = []
        if ROUTER:
            for key, value in list(ROUTER.registry.items()):
                val_url = value.get("url") or value.get("server_url") or ""
                val_node = value.get("node_id") or ""
                if (key in matched_node_ids or 
                    val_node in matched_node_ids or 
                    val_url in matched_node_ids or 
                    (norm_target and val_url and _normalize_local_url(val_url) == norm_target)):
                    keys_to_remove.append(key)
                    if val_url:
                        _remove_persisted_endpoint(val_url)
                elif value.get("type") == "agent" and any(key.startswith(m_id) for m_id in matched_node_ids):
                    keys_to_remove.append(key)
                    
            for k in keys_to_remove:
                if k in ROUTER.registry:
                    del ROUTER.registry[k]
                    
            # Rebuild FAISS index
            ROUTER.build_index()
            
        add_system_log("REGISTRATION", node_id, f"Node successfully disconnected. Removed {len(keys_to_remove)} capabilities from FAISS.")
        return {
            "status": "success",
            "message": f"Node '{node_id}' successfully disconnected and removed from FAISS index."
        }

    @app.post("/discover")
    async def discover(
        request: Request = None,
        query: str = None,
        intent: str = None,
        candidates: int = 1,
        threshold: float = None,
        exclude_node_id: str = None,
        filter_type: str = None,
        prefer: str = "agent",
        payload: Dict[str, Any] = None
    ):
        """
        Phase 1 - Capability Inquiry (IRC-A Protocol v1.3.0).
        Stateless lookup: Asks 'who can solve this, and what parameters do they need?'.
        Returns matching capability metadata with its declared input_schema.
        Prioritizes cognitive agents over tools by default (prefer="agent").
        """
        if payload is None:
            payload = {}
            
        actual_query = intent or query or payload.get("intent") or payload.get("query")
        if not actual_query:
            raise HTTPException(status_code=400, detail="Missing 'intent' or 'query' parameter in request")

        auth_header = payload.get("session_token")
        if not auth_header:
            raise HTTPException(status_code=401, detail="Missing session_token")
            
        try:
            decoded_session = verify_paseto_v4_public(auth_header, GATEWAY_PUBLIC_KEY)
            caller_id = decoded_session["sub"]
            caller_channels = decoded_session.get("channels", ["#public"])
            if decoded_session.get("exp", 0) < time.time():
                raise HTTPException(status_code=401, detail="Session token expired")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"Invalid session token: {e}")
            
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
            
        # Collect all nodes to exclude: caller, explicit exclusions, and visited nodes trace
        visited_header = request.headers.get("x-visited-nodes", "") if request else ""
        visited_nodes = [x.strip() for x in visited_header.split(",") if x.strip()]
        
        raw_exclude = exclude_node_id or payload.get("exclude_nodes") or payload.get("exclude_node_id") or payload.get("visited_nodes")
        exclude_list = []
        if isinstance(raw_exclude, list):
            exclude_list.extend(raw_exclude)
        elif isinstance(raw_exclude, str):
            exclude_list.extend([x.strip() for x in raw_exclude.split(",") if x.strip()])
            
        all_exclusions = set(visited_nodes) | set(exclude_list)
        if caller_id:
            all_exclusions.add(caller_id)
            
        effective_exclude_id = list(all_exclusions)
        req_threshold = threshold if threshold is not None else (payload.get("threshold") if payload.get("threshold") is not None else CONFIG.semantic_threshold)
        req_candidates = candidates if candidates and candidates > 1 else payload.get("candidates", 1)
        req_filter_type = filter_type or payload.get("filter_type") or payload.get("type")
        req_prefer = prefer or payload.get("prefer") or "agent"
        req_target_node = payload.get("target_node")

        result = {"candidates": []}
        best = None
        if req_target_node and ROUTER and req_target_node in ROUTER.registry:
            entry = ROUTER.registry[req_target_node]
            entry_type = entry.get("type", "tool")
            entry_channels = entry.get("channels") or ["#public"]
            norm_entry_channels = {str(c).strip().lstrip("#").lower() for c in entry_channels if c}
            norm_caller_channels = {str(c).strip().lstrip("#").lower() for c in (caller_channels or ["#public"]) if c}
            if req_target_node in all_exclusions:
                raise HTTPException(status_code=403, detail=f"Target capability '{req_target_node}' is excluded.")
            if req_filter_type and entry_type != req_filter_type:
                raise HTTPException(status_code=404, detail=f"Target capability '{req_target_node}' has type '{entry_type}', expected '{req_filter_type}'.")
            item_is_public = not norm_entry_channels or "public" in norm_entry_channels
            if not item_is_public and not norm_entry_channels.intersection(norm_caller_channels):
                raise HTTPException(status_code=403, detail=f"Caller '{caller_id}' lacks channel access to '{req_target_node}'.")
            best = {"skill": req_target_node, "type": entry_type, "data": entry, "score": 1.0}
            result = {"best": best, "candidates": [best]}
        elif req_target_node:
            add_system_log("DISCOVERY", caller_id, f"Directed discovery miss: target_node '{req_target_node}' is not registered.")
            raise HTTPException(status_code=404, detail=f"Requested target_node '{req_target_node}' not found in registry.")
        else:
            result = ROUTER.resolve(
                actual_query, 
                top_k=req_candidates,
                threshold=req_threshold,
                filter_type=req_filter_type,
                prefer=req_prefer,
                agent_channels=caller_channels, 
                exclude_node_id=effective_exclude_id
            )
            best = result.get("best")
        if not best:
            add_system_log("DISCOVERY", caller_id, f"Failed discovery: No capability found matching query '{actual_query}' above threshold {req_threshold}.")
            raise HTTPException(status_code=404, detail=f"No matching capability found above threshold {req_threshold}")
            
        target_node_id = best["skill"]
        target_type = best["type"]
        target_url = best["data"].get("url") or best["data"].get("server_url")
        tool_name = best["data"].get("name", target_node_id)
        input_schema = best["data"].get("input_schema", {})
        output_schema = best["data"].get("output_schema", {})
        description = best["data"].get("description", "")
        
        # Build clean Phase 1 match object
        match_obj = {
            "node_id": target_node_id,
            "tool": tool_name,
            "endpoint": target_url,
            "type": target_type,
            "description": description,
            "input_schema": input_schema,
            "output_schema": output_schema
        }

        # Candidate list if multiple requested
        candidates_list = []
        for cand in result.get("candidates", []):
            c_data = cand.get("data", {})
            candidates_list.append({
                "node_id": cand.get("skill"),
                "tool": c_data.get("name", cand.get("skill")),
                "endpoint": c_data.get("url") or c_data.get("server_url"),
                "type": cand.get("type"),
                "score": cand.get("score"),
                "description": c_data.get("description", ""),
                "input_schema": c_data.get("input_schema", {}),
                "output_schema": c_data.get("output_schema", {})
            })

        # Extract restricted parameters dynamically if present for legacy callers
        restricted_params = {}
        if payload:
            if "restricted_params" in payload and isinstance(payload["restricted_params"], dict):
                restricted_params.update(payload["restricted_params"])
            elif "params" in payload and isinstance(payload["params"], dict):
                restricted_params.update(payload["params"])

        import re
        for param_name, pattern in DYNAMIC_PARAMETER_EXTRACTORS.items():
            if param_name not in restricted_params:
                match = re.search(pattern, actual_query, re.IGNORECASE)
                if match:
                    restricted_params[param_name] = match.group(1)

        # Retrieve prompt_hash if registered for target node
        target_prompt_hash = REGISTERED_NODES.get(target_node_id, {}).get("prompt_hash")
        if not target_prompt_hash:
            target_prompt_hash = best["data"].get("prompt_hash")

        permitted_action = tool_name

        import uuid
        det_expiry = int(time.time()) + 120
        det_claims = {
            "jti": str(uuid.uuid4()),
            "iss": "irca-gateway",
            "sub": caller_id,
            "aud": target_node_id,
            "permitted_action": permitted_action,
            "restricted_params": restricted_params,
            "exp": det_expiry,
            "iat": int(time.time())
        }
        if target_prompt_hash:
            det_claims["expected_prompt_hash"] = target_prompt_hash

        det = sign_paseto_v4_public(
            det_claims,
            GATEWAY_PRIVATE_KEY
        )
        
        base_tools_url = target_url.rstrip("/") + "/tools" if target_type == "tool" and not target_url.endswith("/tools") else target_url

        prepared_args = dict(restricted_params)
        prepared_args["delegated_token"] = det

        prepared_call = {
            "url": base_tools_url,
            "method": "POST",
            "body": {
                "tool": target_node_id,
                "arguments": prepared_args
            }
        } if target_type == "tool" else {
            "url": target_url,
            "method": "POST",
            "headers": {"Authorization": f"Bearer {det}"},
            "body": {"query": actual_query, "params": restricted_params}
        }
        
        add_system_log("DISCOVERY", caller_id, f"Resolved intent '{actual_query}' -> target '{target_node_id}' ({target_url}).")
        
        response_data = {
            "status": "success",
            "match": match_obj,
            "candidates": candidates_list,
            # Legacy compatibility fields
            "det": det,
            "url": target_url,
            "target_node_id": target_node_id,
            "type": target_type,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "restricted_params": restricted_params,
            "prepared_call": prepared_call
        }
        return response_data

    @app.post("/authorize")
    async def authorize(
        request: Request = None,
        payload: Dict[str, Any] = None,
        idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(None, alias="Authorization")
    ):
        """
        Phase 2 - Authorization & DET Minting (IRC-A Protocol v1.3.0).
        Presents intent + concrete arguments.
        Re-evaluates channel masking and match, and mints an ephemeral DET
        with restricted_params cryptographically locked to args.
        """
        if payload is None:
            payload = {}

        intent = payload.get("intent") or payload.get("query")
        tool_name = payload.get("tool")
        args = payload.get("args") or payload.get("restricted_params") or payload.get("params") or {}
        if not isinstance(args, dict):
            args = {}

        if not intent and not tool_name:
            raise HTTPException(status_code=400, detail="Missing 'intent' or 'tool' in authorization request")

        auth_header = payload.get("session_token")
        if not auth_header and authorization:
            if authorization.lower().startswith("bearer "):
                auth_header = authorization[7:].strip()
            else:
                auth_header = authorization.strip()

        if not auth_header:
            raise HTTPException(status_code=401, detail="Missing session_token or Authorization header")

        try:
            decoded_session = verify_paseto_v4_public(auth_header, GATEWAY_PUBLIC_KEY)
            caller_id = decoded_session["sub"]
            caller_channels = decoded_session.get("channels", ["#public"])
            if decoded_session.get("exp", 0) < time.time():
                raise HTTPException(status_code=401, detail="Session token expired")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"Invalid session token: {e}")

        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")

        # Collect all nodes to exclude: caller, explicit exclusions, and visited nodes trace
        visited_header = request.headers.get("x-visited-nodes", "") if request else ""
        visited_nodes = [x.strip() for x in visited_header.split(",") if x.strip()]
        
        raw_exclude = payload.get("exclude_nodes") or payload.get("exclude_node_id") or payload.get("visited_nodes")
        exclude_list = []
        if isinstance(raw_exclude, list):
            exclude_list.extend(raw_exclude)
        elif isinstance(raw_exclude, str):
            exclude_list.extend([x.strip() for x in raw_exclude.split(",") if x.strip()])
            
        all_exclusions = set(visited_nodes) | set(exclude_list)
        if caller_id:
            all_exclusions.add(caller_id)
            
        effective_exclude_id = list(all_exclusions)

        # Re-resolve capability or find direct tool/node match
        target_item = None
        target_node_id = None
        target_type = "tool"
        permitted_action = tool_name
        req_filter_type = payload.get("filter_type") or payload.get("type")

        def _is_channel_authorized(entry_channels):
            item_ch = entry_channels or ["#public"]
            norm_caller = {str(c).strip().lstrip("#").lower() for c in (caller_channels or []) if c}
            norm_item = {str(c).strip().lstrip("#").lower() for c in item_ch if c}
            item_is_public = not norm_item or "public" in norm_item
            return item_is_public or bool(norm_caller.intersection(norm_item))

        # 1. Direct lookup first when target_node or explicit tool_name is provided (Fast-Path)
        direct_candidates = []
        if payload.get("target_node"):
            direct_candidates.append(str(payload.get("target_node")))
        if tool_name and tool_name != "SendMessage" and str(tool_name) not in direct_candidates:
            direct_candidates.append(str(tool_name))

        for cand_id in direct_candidates:
            if cand_id in ROUTER.registry and cand_id not in effective_exclude_id:
                reg_entry = ROUTER.registry[cand_id]
                reg_type = reg_entry.get("type", "tool")
                if req_filter_type and reg_type != req_filter_type:
                    continue
                if _is_channel_authorized(reg_entry.get("channels", ["#public"])):
                    target_item = reg_entry
                    target_node_id = cand_id
                    target_type = reg_type
                    permitted_action = "SendMessage" if target_type == "agent" else reg_entry.get("name", cand_id)
                    break

        # 2. Semantic resolution via ROUTER.resolve if not directly matched
        if not target_item and intent:
            req_threshold = payload.get("threshold") if payload.get("threshold") is not None else CONFIG.semantic_threshold
            result = ROUTER.resolve(
                intent,
                threshold=req_threshold,
                filter_type=req_filter_type,
                prefer=payload.get("prefer", "agent"),
                agent_channels=caller_channels,
                exclude_node_id=effective_exclude_id
            )
            best = result.get("best")
            if best:
                target_node_id = best["skill"]
                target_type = best["type"]
                target_item = best["data"]
                permitted_action = "SendMessage" if target_type == "agent" else best["data"].get("name", target_node_id)

        if not target_item:
            add_system_log("AUTHORIZATION", caller_id, f"Authorization failed: No authorized capability matched intent '{intent}' / tool '{tool_name}'")
            raise HTTPException(status_code=404, detail="No matching authorized capability found")

        target_url = target_item.get("url") or target_item.get("server_url")
        target_prompt_hash = REGISTERED_NODES.get(target_node_id, {}).get("prompt_hash") or target_item.get("prompt_hash")

        if target_type == "agent":
            # Cognitive agents process natural language / SendMessage.
            # Parameter lockdown is only enforced if the agent declared a strict input_schema with properties.
            target_schema = target_item.get("input_schema") or {}
            declared_properties = target_schema.get("properties", {})
            if declared_properties:
                restricted_params = {k: v for k, v in (args or {}).items() if k in declared_properties}
            else:
                restricted_params = {}
        else:
            restricted_params = args or {}

        import uuid
        det_expiry = int(time.time()) + 120
        det_claims = {
            "jti": str(uuid.uuid4()),
            "iss": "irca-gateway",
            "sub": caller_id,
            "aud": target_node_id,
            "permitted_action": permitted_action,
            "restricted_params": restricted_params,
            "exp": det_expiry,
            "iat": int(time.time())
        }
        if target_prompt_hash:
            det_claims["expected_prompt_hash"] = target_prompt_hash

        det = sign_paseto_v4_public(
            det_claims,
            GATEWAY_PRIVATE_KEY
        )

        base_tools_url = target_url.rstrip("/") + "/tools" if target_type == "tool" and not target_url.endswith("/tools") else target_url

        prepared_args = dict(restricted_params)
        prepared_args["delegated_token"] = det

        prepared_call = {
            "url": base_tools_url,
            "method": "POST",
            "body": {
                "tool": target_node_id,
                "arguments": prepared_args
            }
        } if target_type == "tool" else {
            "url": target_url,
            "method": "POST",
            "headers": {"Authorization": f"Bearer {det}"},
            "body": {"query": intent or tool_name, "params": restricted_params}
        }

        add_system_log("AUTHORIZATION", caller_id, f"Authorized execution for '{caller_id}' -> target '{target_node_id}' with restricted_params: {restricted_params}")

        return {
            "status": "success",
            "det": det,
            "delegation_token": det,
            "endpoint": target_url,
            "url": target_url,
            "target_node_id": target_node_id,
            "target": target_node_id,
            "tool": permitted_action,
            "type": target_type,
            "permitted_action": permitted_action,
            "restricted_params": restricted_params,
            "expires_in": 120,
            "prepared_call": prepared_call
        }

 
    @app.post("/mint")
    def mint_token(payload: Dict[str, Any]):
        """
        Manually mint a DET token for a custom target and action.
        """
        target_node_id = payload.get("target_node_id")
        permitted_action = payload.get("permitted_action")
        restricted_params = payload.get("restricted_params", {})
        if not target_node_id or not permitted_action:
            raise HTTPException(status_code=400, detail="Missing target_node_id or permitted_action")
        # Look up prompt_hash for target_node_id
        target_prompt_hash = payload.get("prompt_hash") or REGISTERED_NODES.get(target_node_id, {}).get("prompt_hash")
        if not target_prompt_hash and ROUTER:
            for existing_item in ROUTER.registry.values():
                if existing_item.get("node_id") == target_node_id or existing_item.get("skill") == target_node_id:
                    target_prompt_hash = existing_item.get("prompt_hash")
                    break

        import uuid
        det_expiry = int(time.time()) + 3600
        det_claims = {
            "jti": str(uuid.uuid4()),
            "iss": "irca-gateway-admin",
            "sub": "gateway-admin",
            "aud": target_node_id,
            "permitted_action": permitted_action,
            "restricted_params": restricted_params,
            "exp": det_expiry,
            "iat": int(time.time())
        }
        if target_prompt_hash:
            det_claims["expected_prompt_hash"] = target_prompt_hash

        det = sign_paseto_v4_public(
            det_claims,
            GATEWAY_PRIVATE_KEY
        )
        add_system_log("SYSTEM", "Gateway", f"Manually minted DET token for target '{target_node_id}', action '{permitted_action}'")
        return {"det": det}

    @app.post("/register/agent")
    async def register_agent(url: str, channels: str = "#public", node_id: str = None, prompt_hash: str = None, payload: Dict[str, Any] = None):
        """
        Dynamically register a new A2A Agent URL in runtime, index it in FAISS, and persist it.
        """
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
            
        new_agents = await discover_agents([url], node_id=node_id)
        if not new_agents:
            if node_id and node_id in REGISTERED_NODES and not REGISTERED_NODES[node_id].get("url"):
                del REGISTERED_NODES[node_id]
            add_system_log("ERROR", node_id or url, f"Failed dynamic discovery for Agent at {url}.")
            raise HTTPException(status_code=400, detail=f"Failed to discover agent at {url}")
            
        working_url = list(new_agents.values())[0].get("url") if new_agents else url
        if working_url and working_url != url:
            url = working_url
            
        norm_url = _normalize_local_url(url)
        current_target_id = node_id or (list(new_agents.keys())[0] if new_agents else None)
        channel_list = [ch.strip() for ch in channels.split(",") if ch.strip()]
        new_hash = _compute_skills_hash(new_agents, channel_list, url)

        # Check collision only when an explicit conflicting node_id is provided
        if node_id is not None:
            for reg_id, reg_info in REGISTERED_NODES.items():
                if reg_info.get("url") == url and reg_id != current_target_id:
                    raise HTTPException(
                        status_code=409, 
                        detail=f"Agent URL '{url}' is already registered by node '{reg_id}'"
                    )
            for skill_id, new_item in new_agents.items():
                for existing_id, existing_item in ROUTER.registry.items():
                    existing_node = existing_item.get("node_id") or existing_id
                    existing_url = existing_item.get("url") or ""
                    if existing_node != node_id and _normalize_local_url(existing_url) != norm_url and (
                        existing_item.get("name") == new_item.get("name") and
                        existing_item.get("description") == new_item.get("description")
                    ):
                        raise HTTPException(
                            status_code=409, 
                            detail="An agent with identical semantic metadata is already registered"
                        )

        # FAST PATH: Check if this node is already indexed with identical metadata
        existing_node_info = REGISTERED_NODES.get(current_target_id)
        if existing_node_info and existing_node_info.get("metadata_hash") == new_hash:
            if ROUTER and all(k in ROUTER.registry for k in new_agents.keys()):
                now = time.time()
                REGISTERED_NODES[current_target_id]["last_seen"] = now
                REGISTERED_NODES[current_target_id]["status"] = "healthy"
                REGISTERED_NODES[current_target_id]["url"] = url
                REGISTERED_NODES[current_target_id]["channels"] = channel_list
                if prompt_hash:
                    REGISTERED_NODES[current_target_id]["prompt_hash"] = prompt_hash
                if hasattr(prune_dead_endpoints, "_fail_counts"):
                    prune_dead_endpoints._fail_counts[url] = 0
                persist_endpoint("agent", url)
                add_system_log("REGISTRATION", current_target_id, f"Agent at {url} re-registered. Capabilities unchanged; FAISS index preserved (0ms overhead).")
                return {
                    "status": "success",
                    "message": f"Successfully registered Agent at {url} (cached)",
                    "registered_skills": list(new_agents.keys())
                }

        # Unregister any previous registration for this agent / normalized URL before re-registering
        preserved_pubkey = None
        preserved_prompt_hash = None
        target_ids_to_clean = {current_target_id} | set(new_agents.keys())
        for reg_id, reg_info in list(REGISTERED_NODES.items()):
            reg_url = reg_info.get("url") or ""
            if reg_id in target_ids_to_clean or (norm_url and reg_url and _normalize_local_url(reg_url) == norm_url):
                target_ids_to_clean.add(reg_id)
                if reg_info.get("public_key"):
                    preserved_pubkey = reg_info["public_key"]
                if reg_info.get("prompt_hash"):
                    preserved_prompt_hash = reg_info["prompt_hash"]
                if reg_url and reg_url != url:
                    _remove_persisted_endpoint(reg_url)
                del REGISTERED_NODES[reg_id]

        for existing_id, existing_item in list(ROUTER.registry.items()):
            existing_node = existing_item.get("node_id") or existing_id
            existing_url = existing_item.get("url") or ""
            if existing_id in target_ids_to_clean or existing_node in target_ids_to_clean or (norm_url and existing_url and _normalize_local_url(existing_url) == norm_url):
                if existing_url and existing_url != url:
                    _remove_persisted_endpoint(existing_url)
                del ROUTER.registry[existing_id]

        # Extract prompt_hash from payload if present
        actual_prompt_hash = prompt_hash or preserved_prompt_hash
        if not actual_prompt_hash and payload:
            actual_prompt_hash = payload.get("prompt_hash")

        for skill_id, new_item in new_agents.items():
            target_id = node_id or skill_id
            new_agents[skill_id]["channels"] = channel_list
            new_agents[skill_id]["node_id"] = target_id
            if actual_prompt_hash:
                new_agents[skill_id]["prompt_hash"] = actual_prompt_hash
            if payload and "precomputed_embeddings" in payload:
                pre_embs = payload["precomputed_embeddings"]
                if skill_id in pre_embs:
                    new_agents[skill_id]["precomputed_embedding"] = pre_embs[skill_id]
            
        # Update or add agent skills in registry
        now = time.time()
        for skill_id, item in new_agents.items():
            target_id = node_id or skill_id
            if target_id not in REGISTERED_NODES:
                REGISTERED_NODES[target_id] = {}
            REGISTERED_NODES[target_id]["url"] = url
            REGISTERED_NODES[target_id]["channels"] = channel_list
            REGISTERED_NODES[target_id]["metadata_hash"] = new_hash
            REGISTERED_NODES[target_id]["last_seen"] = now
            REGISTERED_NODES[target_id]["status"] = "healthy"
            if preserved_pubkey:
                REGISTERED_NODES[target_id]["public_key"] = preserved_pubkey
            if actual_prompt_hash:
                REGISTERED_NODES[target_id]["prompt_hash"] = actual_prompt_hash

        ROUTER.update_registry(new_agents)
        ROUTER.build_index()
        
        persist_endpoint("agent", url)
        add_system_log("REGISTRATION", node_id or list(new_agents.keys())[0], f"Successfully registered Agent at {url} on channels {channels}.")
        return {
            "status": "success",
            "message": f"Successfully registered Agent at {url}",
            "registered_skills": list(new_agents.keys())
        }
 
    @app.post("/register/mcp")
    async def register_mcp(url: str, channels: str = "#public", node_id: str = None, payload: Dict[str, Any] = None):
        """
        Dynamically register a new MCP Server URL in runtime, index its tools in FAISS, and persist it.
        """
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
            
        norm_url = _normalize_local_url(url)

        # Check collision only when an explicit conflicting node_id is provided
        if node_id is not None:
            for reg_id, reg_info in REGISTERED_NODES.items():
                if reg_info.get("url") == url and reg_id != node_id:
                    raise HTTPException(
                        status_code=409, 
                        detail=f"MCP Server URL '{url}' is already registered by node '{reg_id}'"
                    )

        new_tools = await discover_tools([url], node_id=node_id)
        if not new_tools:
            if node_id and node_id in REGISTERED_NODES and not REGISTERED_NODES[node_id].get("url"):
                del REGISTERED_NODES[node_id]
            add_system_log("ERROR", node_id or url, f"Failed dynamic discovery for MCP tools at {url}.")
            raise HTTPException(status_code=400, detail=f"Failed to discover MCP tools at {url}")
            
        working_url = list(new_tools.values())[0].get("server_url") if new_tools else url
        if working_url and working_url != url:
            url = working_url
            
        if node_id is not None:
            for tool_name, new_item in new_tools.items():
                for existing_id, existing_item in ROUTER.registry.items():
                    existing_server = existing_item.get("server_url") or existing_item.get("node_id") or ""
                    if existing_id != tool_name and existing_server and existing_server != url and existing_server != node_id and _normalize_local_url(existing_server) != norm_url and (
                        existing_item.get("name") == new_item.get("name") and
                        existing_item.get("description") == new_item.get("description")
                    ):
                        raise HTTPException(
                            status_code=409, 
                            detail="A tool with identical semantic metadata is already registered"
                        )

        effective_node_id = node_id
        target_id = effective_node_id or url
        channel_list = [ch.strip() for ch in channels.split(",") if ch.strip()]
        new_hash = _compute_skills_hash(new_tools, channel_list, url)

        # FAST PATH: Check if this MCP server is already indexed with identical metadata
        existing_node_info = REGISTERED_NODES.get(target_id)
        if existing_node_info and existing_node_info.get("metadata_hash") == new_hash:
            if ROUTER and all(k in ROUTER.registry for k in new_tools.keys()):
                now = time.time()
                REGISTERED_NODES[target_id]["last_seen"] = now
                REGISTERED_NODES[target_id]["status"] = "healthy"
                REGISTERED_NODES[target_id]["url"] = url
                REGISTERED_NODES[target_id]["channels"] = channel_list
                if hasattr(prune_dead_endpoints, "_fail_counts"):
                    prune_dead_endpoints._fail_counts[url] = 0
                persist_endpoint("mcp", url)
                add_system_log("REGISTRATION", target_id, f"MCP Server at {url} re-registered. Tools unchanged; FAISS index preserved (0ms overhead).")
                return {
                    "status": "success",
                    "message": f"Successfully registered MCP Server at {url} (cached)",
                    "registered_tools": list(new_tools.keys())
                }

        # Unregister any previous registration for this MCP server / normalized URL before re-registering
        preserved_pubkey = None
        for reg_id, reg_info in list(REGISTERED_NODES.items()):
            reg_url = reg_info.get("url") or ""
            if reg_id == node_id or reg_url == url or (norm_url and reg_url and _normalize_local_url(reg_url) == norm_url):
                if not effective_node_id and not reg_id.startswith("http"):
                    effective_node_id = reg_id
                    target_id = effective_node_id
                if reg_info.get("public_key"):
                    preserved_pubkey = reg_info["public_key"]
                if reg_url and reg_url != url:
                    _remove_persisted_endpoint(reg_url)
                del REGISTERED_NODES[reg_id]

        for existing_id, existing_item in list(ROUTER.registry.items()):
            existing_server = existing_item.get("server_url") or ""
            existing_node = existing_item.get("node_id") or ""
            if (existing_id in new_tools or 
                (effective_node_id and existing_node == effective_node_id) or 
                (norm_url and existing_server and _normalize_local_url(existing_server) == norm_url)):
                if not effective_node_id and existing_node and not existing_node.startswith("http"):
                    effective_node_id = existing_node
                    target_id = effective_node_id
                if existing_server and existing_server != url:
                    _remove_persisted_endpoint(existing_server)
                del ROUTER.registry[existing_id]

        for tool_name, new_item in new_tools.items():
            new_tools[tool_name]["channels"] = new_item.get("channels") or channel_list
            new_tools[tool_name]["node_id"] = target_id
            if payload and "precomputed_embeddings" in payload:
                pre_embs = payload["precomputed_embeddings"]
                if tool_name in pre_embs:
                    new_tools[tool_name]["precomputed_embedding"] = pre_embs[tool_name]
            
        # Update or add MCP tools in registry
        now = time.time()
        if target_id not in REGISTERED_NODES:
            REGISTERED_NODES[target_id] = {}
        REGISTERED_NODES[target_id]["url"] = url
        REGISTERED_NODES[target_id]["channels"] = channel_list
        REGISTERED_NODES[target_id]["metadata_hash"] = new_hash
        REGISTERED_NODES[target_id]["last_seen"] = now
        REGISTERED_NODES[target_id]["status"] = "healthy"
        if preserved_pubkey:
            REGISTERED_NODES[target_id]["public_key"] = preserved_pubkey

        ROUTER.update_registry(new_tools)
        ROUTER.build_index()
        
        persist_endpoint("mcp", url)
        add_system_log("REGISTRATION", target_id, f"Successfully registered MCP Server at {url} with {len(new_tools)} tools.")
        return {
            "status": "success",
            "message": f"Successfully registered MCP Server at {url}",
            "registered_tools": list(new_tools.keys())
        }

    @app.post("/invoke")
    async def invoke(
        request: Request,
        query: str, 
        target_node: Optional[str] = None,
        payload: Dict[str, Any] = None,
        authorization: Optional[str] = Header(None, alias="Authorization"),
        x_channels: Optional[str] = Header(None, alias="x-channels"),
        x_node_id: Optional[str] = Header(None, alias="x-node-id")
    ):
        """
        Semantically select the best agent and forward the JSON-RPC execution.
        Enforces Logical Channel Masking and caller loop prevention if caller session or channels are provided.
        """
        if not ROUTER:
            raise HTTPException(status_code=503, detail="Gateway not ready")
            
        # Extract caller authentication and channels if provided
        auth_token = None
        if authorization:
            if authorization.lower().startswith("bearer "):
                auth_token = authorization[7:].strip()
            else:
                auth_token = authorization.strip()
        elif payload and payload.get("session_token"):
            auth_token = payload.get("session_token")

        caller_id = x_node_id or (payload.get("caller_id") if payload else None) or (payload.get("node_id") if payload else None)
        caller_channels = None

        if auth_token:
            try:
                decoded = verify_paseto_v4_public(auth_token, GATEWAY_PUBLIC_KEY)
                if decoded.get("sub"):
                    caller_id = decoded["sub"]
                if decoded.get("channels"):
                    caller_channels = decoded["channels"]
            except Exception:
                pass

        if not caller_channels and x_channels:
            caller_channels = [c.strip() for c in x_channels.split(",") if c.strip()]
        elif not caller_channels and payload and payload.get("channels"):
            raw_ch = payload["channels"]
            caller_channels = raw_ch if isinstance(raw_ch, list) else [c.strip() for c in str(raw_ch).split(",") if c.strip()]
        elif not caller_channels and caller_id and caller_id in REGISTERED_NODES:
            caller_channels = REGISTERED_NODES[caller_id].get("channels")

        if not caller_channels:
            caller_channels = ["#public"]

        # Fast-Path directed target_node (§4.3 IRC-A)
        target_direct = target_node or (payload.get("target_node") if payload else None)
        best = None
        if target_direct:
            if ROUTER and target_direct in ROUTER.registry:
                best = {
                    "skill": target_direct,
                    "data": ROUTER.registry[target_direct]
                }
            elif target_direct in REGISTERED_NODES:
                node_data = dict(REGISTERED_NODES[target_direct])
                if not node_data.get("url") and ROUTER and target_direct in ROUTER.registry:
                    node_data["url"] = ROUTER.registry[target_direct].get("url")
                best = {
                    "skill": target_direct,
                    "data": node_data
                }

        if not best:
            req_threshold = payload.get("threshold") if (payload and payload.get("threshold") is not None) else CONFIG.semantic_threshold
            result = ROUTER.resolve(
                query, 
                threshold=req_threshold, 
                filter_type="agent",
                agent_channels=caller_channels,
                exclude_node_id=caller_id
            )
            best = result.get("best")
        
        if not best:
            raise HTTPException(status_code=404, detail=f"No matching agent found above threshold {req_threshold}.")
            
        target_node_id = best.get("skill") or best.get("data", {}).get("node_id") or "agent"
        agent_url = best.get("data", {}).get("url")
        if not agent_url and ROUTER and target_node_id in ROUTER.registry:
            agent_url = ROUTER.registry[target_node_id].get("url")
        if not agent_url:
            raise HTTPException(status_code=502, detail=f"Target agent {target_node_id} has no registered URL")
        
        # Retrieve prompt_hash if registered for target node
        target_prompt_hash = REGISTERED_NODES.get(target_node_id, {}).get("prompt_hash")
        if not target_prompt_hash:
            target_prompt_hash = best["data"].get("prompt_hash")

        import uuid
        det_expiry = int(time.time()) + 3600
        det_claims = {
            "jti": str(uuid.uuid4()),
            "iss": "irca-gateway",
            "sub": caller_id or "gateway-broker",
            "aud": target_node_id,
            "permitted_action": "SendMessage",
            "restricted_params": {},
            "exp": det_expiry,
            "iat": int(time.time())
        }
        if target_prompt_hash:
            det_claims["expected_prompt_hash"] = target_prompt_hash

        det = sign_paseto_v4_public(
            det_claims,
            GATEWAY_PRIVATE_KEY
        )

        # 1. Translate the incoming payload to A2A SendMessage format
        p_dict = payload if isinstance(payload, dict) else {}
        p_params = p_dict.get("params") if isinstance(p_dict.get("params"), dict) else {}
        ctx_id = str(p_dict.get("context_id") or p_dict.get("session_id") or p_params.get("session_id") or "bfa-session-id")
        a2a_payload = {
            "jsonrpc": "2.0",
            "method": "SendMessage",
            "params": {
                "message": {
                    "role": 1, # ROLE_USER
                    "message_id": "bfa-msg-id",
                    "context_id": ctx_id,
                    "parts": [
                        {
                            "text": query
                        }
                    ]
                }
            },
            "id": p_dict.get("id", 1)
        }
        
        # Add system log for Observability Console
        add_system_log("DISCOVERY", target_node_id, f"Resolved query '{query}' -> target '{target_node_id}' ({agent_url}). Mints DET token.")

        # 2. Forward request to A2A Agent with Docker fallback and multi-tenant header propagation
        def _safe_header_val(val: Any) -> str:
            s = str(val).strip()
            try:
                s.encode("ascii")
                return s
            except UnicodeEncodeError:
                import urllib.parse
                return urllib.parse.quote(s)

        forward_headers = {
            "A2A-Version": "1.0",
            "x-det": det,
            "Authorization": f"Bearer {det}"
        }
        fwd_tenant = (
            request.headers.get("x-tenant-id")
            or p_dict.get("tenant_id")
            or p_dict.get("business_id")
            or p_params.get("tenant_id")
            or p_params.get("business_id")
        )
        fwd_prop = (
            request.headers.get("x-property-id")
            or request.headers.get("x-kamra-property")
            or p_dict.get("property_id")
            or p_dict.get("property")
            or p_params.get("property_id")
            or p_params.get("propertyId")
        )
        fwd_hotel = (
            request.headers.get("x-hotel-id")
            or p_dict.get("hotel_id")
            or p_params.get("hotel_id")
            or fwd_prop
        )
        fwd_group = (
            request.headers.get("x-group-id")
            or p_dict.get("group_id")
            or p_params.get("group_id")
        )
        if fwd_tenant:
            forward_headers["X-Tenant-ID"] = _safe_header_val(fwd_tenant)
        if fwd_prop:
            forward_headers["X-Property-ID"] = _safe_header_val(fwd_prop)
            forward_headers["X-Kamra-Property"] = _safe_header_val(fwd_prop)
        if fwd_hotel:
            forward_headers["X-Hotel-ID"] = _safe_header_val(fwd_hotel)
        if fwd_group:
            forward_headers["X-Group-ID"] = _safe_header_val(fwd_group)

        target_urls = [agent_url]
        if os.path.exists("/.dockerenv") and ("127.0.0.1" in agent_url or "localhost" in agent_url):
            target_urls.append(agent_url.replace("127.0.0.1", "host.docker.internal").replace("localhost", "host.docker.internal"))
        elif not os.path.exists("/.dockerenv") and "host.docker.internal" in agent_url:
            target_urls.append(agent_url.replace("host.docker.internal", "127.0.0.1"))

        response_json = None
        last_exc = None
        async with httpx.AsyncClient(timeout=30.0) as client:
            for t_url in target_urls:
                try:
                    response = await client.post(
                        t_url, 
                        json=a2a_payload,
                        headers=forward_headers
                    )
                    response_json = response.json()
                    break
                except Exception as e:
                    last_exc = e
                    continue

        if response_json is None:
            add_system_log("ERROR", target_node_id, f"Execution failed for query '{query}': {last_exc}")
            raise HTTPException(
                status_code=502, 
                detail=f"Failed to forward request to Agent at {agent_url}: {last_exc}"
            )
                
        # 3. Translate the outgoing A2A response back to the frontend format
        if "error" in response_json:
            return response_json
            
        text_response = "Sin respuesta estructurada del agente."
        if "result" in response_json and "message" in response_json["result"]:
            parts = response_json["result"]["message"].get("parts", [])
            if parts:
                text_response = parts[0].get("text", "")
                
        return {
            "jsonrpc": "2.0",
            "result": {
                "output": {
                    "text": text_response
                }
            },
            "id": response_json.get("id", 1)
        }

    return app


# Standard Mangum Handler for AWS Lambda deployments
try:
    from mangum import Mangum
    app = create_gateway_app()
    handler = Mangum(app)
except ImportError:
    # Mangum optional
    pass


def main():
    """
    CLI execution entry point to start the IRC-A Gateway using uvicorn.
    """
    import uvicorn
    # Load dotenv if present
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    host = os.getenv("BFA_GATEWAY_HOST", "127.0.0.1")
    port = int(os.getenv("BFA_GATEWAY_PORT", "8000"))
    
    # Check if OpenAI API Key is loaded
    openai_key = os.getenv("OPENAI_API_KEY", "").strip().strip("'\"")
    if openai_key:
        os.environ["BFA_USE_OPENAI_EMBEDDINGS"] = "true"
        os.environ["BFA_USE_MOCK_EMBEDDINGS"] = "false"
        print("IRC-A Gateway: Found OpenAI API key, activating OpenAI Embeddings!")
    else:
        # Check if local dependencies are missing
        try:
            import sentence_transformers
            os.environ["BFA_USE_MOCK_EMBEDDINGS"] = "false"
            os.environ["BFA_USE_OPENAI_EMBEDDINGS"] = "false"
        except ImportError:
            os.environ["BFA_USE_MOCK_EMBEDDINGS"] = "true"
            os.environ["BFA_USE_OPENAI_EMBEDDINGS"] = "false"
            print("IRC-A Gateway: Falling back to DummyEmbedder (offline mock).")

    import logging

    enable_access_log = os.getenv("BFA_ACCESS_LOG", "false").lower() in ("true", "1", "yes")
    if not enable_access_log:
        logging.getLogger("uvicorn.access").disabled = True
    else:
        class EndpointFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                msg = record.getMessage()
                polling_paths = ["GET /skills", "GET /gateway-logs", "GET /token-metrics", "GET /logs"]
                return not any(path in msg for path in polling_paths)

        logging.getLogger("uvicorn.access").addFilter(EndpointFilter())

    gateway_app = create_gateway_app()
    uvicorn.run(gateway_app, host=host, port=port, access_log=enable_access_log)

