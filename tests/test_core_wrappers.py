import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from starlette.testclient import TestClient
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from bfa_sdk.core.mcp import BFAMCP
from bfa_sdk.core.agent import BFAAgent, BFAAgentExecutor

# 1. Test BFAMCP Wrapper
def test_mcp_wrapper():
    mcp_server = BFAMCP("MDBank MCP", version="1.2.3")
    
    @mcp_server.tool(
        tags=["test_tag"],
        examples=["example 1"],
        output_schema={"type": "object", "properties": {"result": {"type": "string"}}}
    )
    def dummy_tool(param: str) -> str:
        """This is a dummy tool for testing."""
        return f"Result: {param}"
        
    @mcp_server.resource("schema://test")
    def dummy_resource() -> str:
        return "resource-content"
        
    @mcp_server.prompt
    def dummy_prompt() -> str:
        return "prompt-content"
        
    client = TestClient(mcp_server.app)
    
    # Query /tools endpoint
    response = client.get("/tools")
    assert response.status_code == 200
    tools = response.json()
    
    assert len(tools) == 1
    tool = tools[0]
    assert tool["name"] == "dummy_tool"
    assert tool["description"] == "This is a dummy tool for testing."
    assert "test_tag" in tool["annotations"]["tags"]
    assert "example 1" in tool["annotations"]["examples"]
    assert isinstance(tool["inputSchema"], dict)
    assert tool["outputSchema"] == {"type": "object", "properties": {"result": {"type": "string"}}}
    assert tool["output_schema"] == {"type": "object", "properties": {"result": {"type": "string"}}}

    # Direct P2P execution with legacy _det stripped cleanly
    exec_res = client.post("/tools", json={"tool": "dummy_tool", "arguments": {"param": "abc", "_det": "v4.token"}})
    assert exec_res.status_code == 200
    assert "Result: abc" in exec_res.text
# 2. Test BFAMCP register and list tools exceptions
@pytest.mark.anyio
@patch("httpx.AsyncClient.post")
async def test_mcp_register_with_gateway(mock_post):
    mcp_server = BFAMCP("MDBank MCP")
    
    # Success Case
    mock_res = MagicMock()
    mock_res.status_code = 200
    mock_post.return_value = mock_res
    success = await mcp_server.register_with_gateway("http://localhost:8000", "http://localhost:8001")
    assert success is True
    
    # Failure Case 1: Status Code 500
    mock_res.status_code = 500
    success = await mcp_server.register_with_gateway("http://localhost:8000", "http://localhost:8001")
    assert success is False

    # Failure Case 2: Exception raised
    mock_post.side_effect = Exception("network connection failed")
    success = await mcp_server.register_with_gateway("http://localhost:8000", "http://localhost:8001")
    assert success is False

@pytest.mark.anyio
async def test_mcp_list_tools_exception():
    mcp_server = BFAMCP("MDBank MCP")
    # Force list_tools to raise an exception
    mcp_server.mcp.list_tools = AsyncMock(side_effect=Exception("mock list tools error"))
    
    response = await mcp_server._list_tools_handler()
    assert response.status_code == 500
    assert "Failed to list tools" in response.body.decode()

# 3. Test BFAAgent Wrapper
class MockAgent(BFAAgent):
    async def run(self, user_message: str, context: RequestContext) -> str:
        if user_message == "throw_error":
            raise ValueError("custom agent error")
        return f"Processed: {user_message}"

def test_agent_wrapper():
    agent = MockAgent(
        agent_id="test_agent",
        name="Test Agent",
        description="Subclass of BFAAgent for unit testing",
        url="http://localhost:8002",
        tags=["unit_test", "mock"],
        examples=["test message"]
    )
    
    client = TestClient(agent.app)
    
    # 1. Query /.well-known/agent-card.json endpoint
    response = client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card = response.json()
    assert card["name"] == "Test Agent"
    assert card["description"] == "Subclass of BFAAgent for unit testing"
    assert card["skills"][0]["name"] == "Test Agent"
    
    # 2. Query JSON-RPC execution endpoint
    rpc_payload = {
        "jsonrpc": "2.0",
        "method": "SendMessage",
        "params": {
            "message": {
                "role": 1,
                "message_id": "test-msg-id",
                "context_id": "test-session-id",
                "parts": [
                    {
                        "text": "hello BFA"
                    }
                ]
            }
        },
        "id": 42
    }
    headers = {"A2A-Version": "1.0"}
    response = client.post("/", json=rpc_payload, headers=headers)
    assert response.status_code == 200
    rpc_res = response.json()
    
    assert rpc_res["jsonrpc"] == "2.0"
    assert rpc_res["id"] == 42
    assert "Processed: hello BFA" in rpc_res["result"]["message"]["parts"][0]["text"]

# Test Agent Executor cancel and exception branches
@pytest.mark.anyio
async def test_agent_executor_cancel_and_error():
    agent = MockAgent(
        agent_id="test_agent",
        name="Test Agent",
        description="desc",
        tags=["tag"],
        examples=["ex"],
        url="http://localhost:8002"
    )
    executor = BFAAgentExecutor(agent)
    
    # Test cancel method
    context = MagicMock()
    event_queue = MagicMock()
    await executor.cancel(context, event_queue) # should execute pass cleanly
    
    # Test error path during execute
    mock_context = MagicMock()
    mock_context.get_user_input.return_value = "throw_error"
    
    mock_event_queue = AsyncMock()
    await executor.execute(mock_context, mock_event_queue)
    
    mock_event_queue.enqueue_event.assert_called_once()
    args, kwargs = mock_event_queue.enqueue_event.call_args
    # Check that error is in the text of the message
    msg_obj = args[0]
    assert "Error in Agent execution: custom agent error" in msg_obj.parts[0].text

@pytest.mark.anyio
@patch("httpx.AsyncClient.post")
async def test_agent_register_with_gateway(mock_post):
    agent = MockAgent(
        agent_id="test_agent",
        name="Test Agent",
        description="desc",
        tags=["tag"],
        examples=["ex"],
        url="http://localhost:8002"
    )
    
    # Success Case
    mock_res = MagicMock()
    mock_res.status_code = 200
    mock_post.return_value = mock_res
    
    success = await agent.register_with_gateway("http://localhost:8000")
    assert success is True

    # Fast-path Case: valid session returns True immediately without making a network call
    mock_post.reset_mock()
    success = await agent.register_with_gateway("http://localhost:8000")
    assert success is True
    mock_post.assert_not_called()
    
    # Failure Case 1: Status Code 500 (with force=True to bypass fast-path)
    mock_res.status_code = 500
    mock_post.return_value = mock_res
    success = await agent.register_with_gateway("http://localhost:8000", force=True)
    assert success is False
    
    # Failure Case 2: Exception raised (with force=True to bypass fast-path)
    mock_post.side_effect = Exception("network connection failed")
    success = await agent.register_with_gateway("http://localhost:8000", force=True)
    assert success is False


def test_bfa_agent_parse_tool_output():
    class DummyAgent(BFAAgent):
        async def run(self, msg, ctx):
            return "ok"

    agent = DummyAgent("test_parse", "Test", "desc", ["t"], ["e"], "http://127.0.0.1:8200")
    
    # 1. Parse JSON string
    res = agent.parse_tool_output('{"status": "success", "count": 42}')
    assert isinstance(res, dict)
    assert res["count"] == 42
    
    # 2. Parse dictionary with schema validation
    schema = {
        "type": "object",
        "required": ["status", "count", "missing_field"],
        "properties": {"status": {"type": "string"}}
    }
    res_validated = agent.parse_tool_output(res, output_schema=schema)
    assert res_validated["_schema_validation"]["valid"] is False
    assert "missing_field" in res_validated["_schema_validation"]["missing_fields"]

    # 3. Valid schema
    valid_schema = {
        "type": "object",
        "required": ["status", "count"]
    }
    res_ok = agent.parse_tool_output('{"status": "ok", "count": 10}', output_schema=valid_schema)
    assert res_ok["count"] == 10
    assert "_schema_validation" not in res_ok


def test_mcp_wrapper_per_tool_channels():
    mcp_server = BFAMCP("Mixed MCP", version="1.0.0")

    @mcp_server.tool(tags=["public"], examples=["public info"])
    def public_tool() -> str:
        """Public tool inheriting server channels."""
        return "public"

    @mcp_server.tool(
        tags=["admin"],
        examples=["private toggle"],
        channels=["#gerencia", "#employee"],
    )
    def private_tool() -> str:
        """Private tool restricted to specific channels."""
        return "private"

    client = TestClient(mcp_server.app)
    res = client.get("/tools")
    assert res.status_code == 200
    by_name = {t["name"]: t for t in res.json()}
    assert "channels" not in by_name["public_tool"]
    assert "channels" not in by_name["public_tool"]["annotations"]
    assert by_name["private_tool"]["channels"] == ["#gerencia", "#employee"]
    assert by_name["private_tool"]["annotations"]["channels"] == ["#gerencia", "#employee"]




