# Copyright (c) 2026 Sandro G. All rights reserved.
# Licensed under AGPLv3 / Commercial Dual License.
import inspect
import os
import asyncio
from contextlib import asynccontextmanager
from typing import Dict, Any, List, Callable, Optional, Union
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives import serialization
from irca_sdk.core.paseto import verify_paseto_v4_public

class ReplayPreventionCache:
    def __init__(self, maxsize=1000):
        import collections
        self.cache = collections.OrderedDict()
        self.maxsize = maxsize

    def check_and_add(self, jti: str) -> bool:
        if not jti:
            return False
        if jti in self.cache:
            return True
        self.cache[jti] = True
        if len(self.cache) > self.maxsize:
            self.cache.popitem(last=False)
        return False

class IRCAMCP:
    """
    Wrapper around FastMCP to automatically expose a standard metadata /tools route.
    Tracks custom tags and examples to allow semantic routing of tools in the IRC-A network.
    Enforces offline DET cryptographic token validation for secured tools.
    """
    def __init__(self, name: str, node_id: str = None, gateway_public_key: Any = None, gateway_url: str = None, **kwargs):
        self.name = name
        self.node_id = node_id or name
        self.mcp = FastMCP(name, **kwargs)
        self.tool_metadata: Dict[str, Dict[str, Any]] = {}
        self.gateway_url = gateway_url or os.getenv("BFA_GATEWAY_URL")
        self.replay_cache = ReplayPreventionCache()
        
        # Load/Generate keys
        self._private_key = ed25519.Ed25519PrivateKey.generate()
        self._public_key = self._private_key.public_key()
        
        if isinstance(gateway_public_key, str):
            self.gateway_public_key = serialization.load_pem_public_key(gateway_public_key.encode("utf-8"))
        else:
            self.gateway_public_key = gateway_public_key

        # Resolve channels
        raw_channels = os.getenv("IRCA_CHANNELS", "#public")
        self.channels = [ch.strip() for ch in raw_channels.split(",")]
        
        self.session_token = None

        # Download gateway public key if missing
        if not self.gateway_public_key and self.gateway_url:
            try:
                import httpx
                res = httpx.get(f"{self.gateway_url.rstrip('/')}/public_key", timeout=1.0)
                if res.status_code == 200:
                    pem_str = res.json().get("public_key")
                    self.gateway_public_key = serialization.load_pem_public_key(pem_str.encode("utf-8"))
            except Exception as e:
                print(f"BFAMCP Warning: Could not download gateway public key: {e}")

        # Register the standard BFA discovery route
        @self.mcp.custom_route("/tools", methods=["GET"])
        async def list_tools_endpoint(request: Request) -> JSONResponse:
            return await self._list_tools_handler()

        # Custom POST endpoint for direct P2P HTTP tool calls
        @self.mcp.custom_route("/tools", methods=["POST"])
        async def call_tool_endpoint(request: Request) -> JSONResponse:
            try:
                body = await request.json()
            except Exception:
                body = {}
            
            tool_name = body.get("tool")
            arguments = body.get("arguments", {})
            
            if not tool_name:
                return JSONResponse(status_code=400, content="Missing 'tool' field in request body")

            # Clean protocol metadata keys that are not part of the tool's signature
            clean_arguments = dict(arguments) if isinstance(arguments, dict) else {}
            clean_arguments.pop("_det", None)
            if not self.tool_metadata.get(tool_name, {}).get("has_delegated_token", False):
                clean_arguments.pop("delegated_token", None)
                
            try:
                # Invoke the tool via FastMCP's call_tool
                result_objects = await self.mcp.call_tool(tool_name, clean_arguments)
                # Format text content list to string
                result_text = ""
                if hasattr(result_objects, "content") and result_objects.content:
                    result_text = "\n".join([c.text for c in result_objects.content if hasattr(c, "text")])
                elif result_objects and hasattr(result_objects, "__iter__") and not isinstance(result_objects, (str, bytes)):
                    result_text = "\n".join([r.text for r in result_objects if hasattr(r, "text")])
                elif hasattr(result_objects, "text"):
                    result_text = result_objects.text
                else:
                    result_text = str(result_objects)
                    
                return JSONResponse(status_code=200, content=result_text)
            except ValueError as val_err:
                # DET validation or parameter lockdown failures return 400
                return JSONResponse(status_code=400, content=str(val_err))
            except Exception as e:
                if "DET Token validation failed" in str(e):
                    return JSONResponse(status_code=400, content=str(e))
                return JSONResponse(status_code=500, content=f"Tool execution failed: {e}")

        # Cache Starlette/ASGI app and register shutdown hook to disconnect cleanly
        self._asgi_app = self.mcp.http_app()
        async def shutdown_event():
            if self.gateway_url:
                try:
                    import httpx
                    async with httpx.AsyncClient() as client:
                        await client.post(
                            f"{self.gateway_url.rstrip('/')}/register/disconnect",
                            json={"node_id": self.node_id},
                            timeout=3
                        )
                except Exception as e:
                    print(f"BFAMCP Warning: Failed to disconnect from gateway on shutdown: {e}")

        # Register lifespan-based teardown handler dynamically
        old_lifespan = self._asgi_app.router.lifespan_context
        @asynccontextmanager
        async def wrapped_lifespan(app_inst):
            async with old_lifespan(app_inst) as yielded_val:
                yield yielded_val
                await shutdown_event()
        self._asgi_app.router.lifespan_context = wrapped_lifespan

    @property
    def app(self):
        """
        Exposes the Starlette/ASGI application for uvicorn deployment.
        """
        return self._asgi_app

    def tool(
        self,
        name: str = None,
        description: str = None,
        tags: List[str] = None,
        examples: List[str] = None,
        output_schema: Optional[Any] = None,
        channels: Optional[Union[List[str], str]] = None
    ):
        """
        Decorator to register a tool on the MCP instance.
        Stores tags, examples, output_schema, and optional per-tool channels for vector search indexing,
        fine-grained ACL masking, and client validation.
        Automatically injects offline DET validation if 'delegated_token' is expected in arguments.
        """
        def decorator(func: Callable):
            tool_name = name or func.__name__
            sig = inspect.signature(func)
            
            eff_output_schema = output_schema
            if eff_output_schema is None:
                ret_ann = sig.return_annotation
                if ret_ann is not inspect.Signature.empty and ret_ann is not None:
                    if hasattr(ret_ann, "model_json_schema"):
                        eff_output_schema = ret_ann.model_json_schema()
                    elif hasattr(ret_ann, "schema"):
                        eff_output_schema = ret_ann.schema()
            elif hasattr(eff_output_schema, "model_json_schema"):
                eff_output_schema = eff_output_schema.model_json_schema()
            elif hasattr(eff_output_schema, "schema"):
                eff_output_schema = eff_output_schema.schema()

            has_det = "delegated_token" in sig.parameters
            tool_meta = {
                "tags": tags or [],
                "examples": examples or [],
                "output_schema": eff_output_schema or {},
                "has_delegated_token": has_det
            }
            if channels:
                if isinstance(channels, str):
                    norm_ch = [ch.strip() for ch in channels.split(",") if ch.strip()]
                else:
                    norm_ch = [str(ch).strip() for ch in channels if str(ch).strip()]
                if norm_ch:
                    tool_meta["channels"] = norm_ch
            self.tool_metadata[tool_name] = tool_meta
            
            if has_det:
                import functools
                if inspect.iscoroutinefunction(func):
                    @functools.wraps(func)
                    async def async_wrapper(*args, **kwargs):
                        bound = sig.bind(*args, **kwargs)
                        bound.apply_defaults()
                        token = bound.arguments.get("delegated_token")
                        
                        if not token or not self.verify_incoming_det(token, tool_name, bound.arguments):
                            raise ValueError(f"IRC-A DET Token validation failed for action '{tool_name}'")
                        return await func(*args, **kwargs)
                    wrapped_func = async_wrapper
                else:
                    @functools.wraps(func)
                    def sync_wrapper(*args, **kwargs):
                        bound = sig.bind(*args, **kwargs)
                        bound.apply_defaults()
                        token = bound.arguments.get("delegated_token")
                        
                        if not token or not self.verify_incoming_det(token, tool_name, bound.arguments):
                            raise ValueError(f"IRC-A DET Token validation failed for action '{tool_name}'")
                        return func(*args, **kwargs)
                    wrapped_func = sync_wrapper
            else:
                wrapped_func = func

            # Register with underlying FastMCP
            mcp_decorator = self.mcp.tool(name=name, description=description)
            mcp_decorator(wrapped_func)
            return wrapped_func
        return decorator

    def resource(self, uri: str):
        """
        Exposes the standard FastMCP resource decorator.
        """
        return self.mcp.resource(uri)

    def prompt(self, func: Callable):
        """
        Exposes the standard FastMCP prompt decorator.
        """
        return self.mcp.prompt(func)

    def verify_incoming_det(self, delegated_token: str, expected_action: str, runtime_args: dict) -> bool:
        """
        Offline Verification of the Delegated Execution Token (DET).
        Enforces Gateway signature check, scope limit, and parameter constraints.
        """
        if not self.gateway_public_key:
            if self.gateway_url:
                try:
                    import httpx
                    res = httpx.get(f"{self.gateway_url.rstrip('/')}/public_key", timeout=1.0)
                    if res.status_code == 200:
                        pem_str = res.json().get("public_key")
                        self.gateway_public_key = serialization.load_pem_public_key(pem_str.encode("utf-8"))
                        print("BFAMCP: Lazily downloaded gateway public key successfully.")
                except Exception as e:
                    print(f"BFAMCP Warning: Failed to lazily fetch gateway public key: {e}")

            if not self.gateway_public_key:
                print("BFAMCP verify_incoming_det check failed: gateway_public_key is None")
                return False
        try:
            import time
            decoded_det = verify_paseto_v4_public(delegated_token, self.gateway_public_key)
            
            # Clock skew validation (5s tolerance)
            exp = decoded_det.get("exp", 0)
            if exp + 5 < time.time():
                print("BFAMCP verify_incoming_det check failed: Token expired")
                return False
                
            # Replay Attack prevention check
            jti = decoded_det.get("jti")
            if self.replay_cache.check_and_add(jti):
                print(f"BFAMCP verify_incoming_det check failed: Replay attack detected for jti '{jti}'")
                return False
            
            # Audience validation (accepts server node_id or expected_action)
            aud = decoded_det.get("aud")
            if aud not in (self.node_id, expected_action):
                print(f"BFAMCP verify_incoming_det check failed: aud '{aud}' not in {(self.node_id, expected_action)}")
                return False
                
            # Scope validation
            permitted = decoded_det.get("permitted_action")
            if permitted != expected_action:
                print(f"BFAMCP verify_incoming_det check failed: permitted_action '{permitted}' != expected_action '{expected_action}'")
                return False
                
            # Parameter lockdown verification
            for key, value in decoded_det.get("restricted_params", {}).items():
                if runtime_args.get(key) != value:
                    print(f"BFAMCP verify_incoming_det check failed: parameter lockdown check for '{key}' failed. Expected '{value}', got '{runtime_args.get(key)}'")
                    return False
                    
            print(f"BFAMCP verify_incoming_det check PASSED for action '{expected_action}'!")
            return True
        except Exception as e:
            print(f"BFAMCP verify_incoming_det exception: {e}")
            return False

    async def _list_tools_handler(self) -> JSONResponse:
        try:
            mcp_tools = await self.mcp.list_tools()
            tools_list = []
            
            for tool in mcp_tools:
                input_schema = {}
                if hasattr(tool, "parameters") and tool.parameters:
                    input_schema = tool.parameters
                elif hasattr(tool, "input_model") and tool.input_model:
                    input_schema = tool.input_model.model_json_schema()
                
                meta = self.tool_metadata.get(tool.name, {"tags": [], "examples": [], "output_schema": {}})
                out_schema = meta.get("output_schema", {})
                annotations = {
                    "tags": meta.get("tags", []),
                    "examples": meta.get("examples", [])
                }
                tool_channels = meta.get("channels")
                if tool_channels:
                    annotations["channels"] = list(tool_channels)

                tool_entry = {
                    "name": tool.name,
                    "description": tool.description or "",
                    "inputSchema": input_schema,
                    "outputSchema": out_schema,
                    "output_schema": out_schema,
                    "annotations": annotations
                }
                if tool_channels:
                    tool_entry["channels"] = list(tool_channels)
                tools_list.append(tool_entry)
            return JSONResponse(tools_list)
        except Exception as e:
            return JSONResponse(
                {"error": "Failed to list tools", "details": str(e)}, 
                status_code=500
            )

    async def register_with_gateway(self, gateway_url: str, mcp_url: str) -> bool:
        """
        Dynamically register this MCP server with BFA Gateway using cryptographic challenge-response,
        falling back to simple registration if unsupported.
        """
        import httpx
        
        import asyncio
        # Delay slightly to allow the local FastMCP port to bind and listen
        await asyncio.sleep(1.0)
        
        self.gateway_url = gateway_url
        init_url = f"{gateway_url.rstrip('/')}/register/init"
        verify_url = f"{gateway_url.rstrip('/')}/register/verify"
        fallback_url = f"{gateway_url.rstrip('/')}/register/mcp"
        
        try:
            # 1. Initialize
            async with httpx.AsyncClient() as client:
                # Try to download gateway public key if still missing
                if not self.gateway_public_key:
                    try:
                        res_pub = await client.get(f"{gateway_url.rstrip('/')}/public_key", timeout=5)
                        if res_pub.status_code == 200:
                            pem_str = res_pub.json().get("public_key")
                            from cryptography.hazmat.primitives.serialization import load_pem_public_key
                            self.gateway_public_key = load_pem_public_key(pem_str.encode("utf-8"))
                    except Exception as e:
                        print(f"BFAMCP Warning: Could not download gateway public key during registration: {e}")
 
                res = await client.post(init_url, json={"node_id": self.node_id, "channels": self.channels}, timeout=5)
                if res.status_code in (404, 405, 501):
                    raise NotImplementedError("Gateway does not support cryptographic challenge-response")
                if res.status_code != 200:
                    raise NotImplementedError()
                challenge = res.json()["challenge_bytes"]
                
                # 2. Sign Challenge
                signature = self._private_key.sign(
                    challenge.encode("utf-8")
                )
                
                # 3. Verify Challenge
                pem = self._public_key.public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo
                ).decode("utf-8")
                
                res_verify = await client.post(verify_url, json={
                    "node_id": self.node_id,
                    "signature": signature.hex(),
                    "public_key": pem
                }, timeout=5)
                
                if res_verify.status_code == 200:
                    data = res_verify.json()
                    self.session_token = data["session_token"]
                    
                    # Also register URL/channels
                    await client.post(
                        fallback_url,
                        params={"url": mcp_url, "channels": ",".join(self.channels), "node_id": self.node_id},
                        timeout=5
                    )
                    self._start_heartbeat_task()
                    print(f"BFAMCP: Successfully registered '{self.node_id}' via cryptographic handshake.")
                    return True
                else:
                    raise NotImplementedError()
        except (NotImplementedError, KeyError, Exception):
            # Fallback simple registration
            try:
                async with httpx.AsyncClient() as client:
                    res_simple = await client.post(
                        fallback_url,
                        params={"url": mcp_url, "channels": ",".join(self.channels), "node_id": self.node_id},
                        timeout=5
                    )
                    if res_simple.status_code == 200:
                        self._start_heartbeat_task()
                        print(f"BFAMCP: Successfully registered '{self.node_id}' via simple registration fallback.")
                        return True
                    else:
                        print(f"BFAMCP Error: Registration fallback failed with status {res_simple.status_code}: {res_simple.text}")
                        return False
            except Exception as ex:
                print(f"BFAMCP Error: Failed to connect to Gateway fallback at {fallback_url}: {ex}")
                return False

    def _start_heartbeat_task(self):
        """Starts background heartbeat loop if event loop is running."""
        try:
            loop = asyncio.get_running_loop()
            current_task = getattr(self, "_heartbeat_task", None)
            if current_task is None or current_task.done():
                self._stop_heartbeat = False
                self._heartbeat_task = loop.create_task(self._heartbeat_loop())
        except RuntimeError:
            pass

    async def _heartbeat_loop(self):
        """Periodically pushes lightweight heartbeat to Gateway every 30-45s with jitter."""
        import random
        while not getattr(self, "_stop_heartbeat", False):
            try:
                sleep_sec = 35.0 + random.uniform(-5.0, 5.0)
                await asyncio.sleep(sleep_sec)
                if getattr(self, "gateway_url", None) and getattr(self, "session_token", None):
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.post(
                            f"{self.gateway_url.rstrip('/')}/heartbeat",
                            json={"node_id": self.node_id, "session_token": self.session_token}
                        )
            except asyncio.CancelledError:
                break
            except Exception:
                pass


# Backward compatibility alias
BFAMCP = IRCAMCP
