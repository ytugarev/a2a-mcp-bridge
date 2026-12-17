"""End to end: MCP client -> bridge -> live A2A server, over real HTTP.

Runs every case against an A2A 1.0 and an A2A 0.3 agent, streaming and not,
since the SDK uses a different transport for each.
"""

import re
import socket
import threading
import time

import pytest
import uvicorn
from a2a.helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, Part
from mcp import Client
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a_mcp_bridge import server


class _Agent(AgentExecutor):
    """`ask` asks a question, `fail` fails, anything else is echoed in chunks."""

    async def execute(self, context, event_queue):
        if context.current_task is None:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        text = context.get_user_input()
        if text == "ask":
            question = updater.new_agent_message([Part(text="which env?")])
            await updater.requires_input(question)
        elif text == "fail":
            await updater.failed(updater.new_agent_message([Part(text="boom")]))
        else:
            await updater.add_artifact([Part(text="echo:")], artifact_id="a1")
            await updater.add_artifact(
                [Part(text=text)], artifact_id="a1", append=True, last_chunk=True
            )
            await updater.complete()

    async def cancel(self, context, event_queue):
        raise NotImplementedError


def _card_json(version: str, url: str, streaming: bool) -> dict:
    card = {
        "name": "Echo",
        "description": "Echoes things",
        "version": "1",
        "capabilities": {"streaming": streaming},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "e", "name": "echo", "description": "d", "tags": ["t"]}],
    }
    if version == "0.3":
        return card | {
            "protocolVersion": "0.3.0",
            "url": url,
            "preferredTransport": "JSONRPC",
        }
    interface = {"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    return card | {"supportedInterfaces": [interface]}


@pytest.fixture(
    params=[("1.0", True), ("1.0", False), ("0.3", True), ("0.3", False)],
    ids=lambda p: f"a2a-{p[0]}-{'streaming' if p[1] else 'blocking'}",
)
def agent(request):
    """Serves the agent on a free port; yields (url, JSON-RPC methods called)."""
    version, streaming = request.param
    methods: list[str] = []
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        handler = DefaultRequestHandler(
            agent_executor=_Agent(),
            task_store=InMemoryTaskStore(),
            agent_card=AgentCard(
                name="Echo",
                capabilities=AgentCapabilities(streaming=streaming),
                supported_interfaces=[
                    AgentInterface(
                        url=url, protocol_binding="JSONRPC", protocol_version=version
                    )
                ],
            ),
        )
        rpc = create_jsonrpc_routes(handler, "/", enable_v0_3_compat=version == "0.3")
        card = _card_json(version, url, streaming)

        async def serve_card(_request):
            return JSONResponse(card)

        app = Starlette(routes=[Route("/.well-known/agent-card.json", serve_card), *rpc])

        async def recording_app(scope, receive, send):
            async def recording_receive():
                event = await receive()
                if scope["type"] == "http":
                    found = re.search(rb'"method":\s*"([^"]+)"', event.get("body", b""))
                    if found:
                        methods.append(found[1].decode())
                return event

            await app(scope, recording_receive, send)

        uv = uvicorn.Server(uvicorn.Config(recording_app, log_level="warning"))
        thread = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not uv.started:
            assert time.monotonic() < deadline, "A2A test server did not start"
            time.sleep(0.01)
        yield url, methods, version, streaming
        uv.should_exit = True
        thread.join(10)


async def _call(client, tool, **args) -> str:
    result = await client.call_tool(tool, args)
    assert not result.is_error, result
    return result.content[0].text


def _ids(text: str) -> dict:
    found = re.search(r"\[a2a task_id=(\S+) context_id=(\S+)\]$", text)
    assert found, text
    return {"task_id": found[1], "context_id": found[2]}


@pytest.mark.asyncio
async def test_get_agent_card(agent):
    async with Client(server.mcp) as client:
        text = await _call(client, "get_agent_card", agent_url=agent[0])
    assert text == "Agent Name: Echo\nDescription: Echoes things\nSkills: echo"


@pytest.mark.asyncio
async def test_send_message_then_get_task(agent):
    url, methods, version, streaming = agent
    async with Client(server.mcp) as client:
        sent = await _call(client, "send_a2a_message", message="héllo", agent_url=url)
        assert sent.startswith("echo:\nhéllo\n\n[a2a ")
        task_id = _ids(sent)["task_id"]
        fetched = await _call(client, "get_a2a_task", task_id=task_id, agent_url=url)
    assert fetched == sent
    assert methods == {
        ("1.0", True): ["SendStreamingMessage", "GetTask"],
        ("1.0", False): ["SendMessage", "GetTask"],
        ("0.3", True): ["message/stream", "tasks/get"],
        ("0.3", False): ["message/send", "tasks/get"],
    }[version, streaming]


@pytest.mark.asyncio
async def test_input_required_continues_same_task(agent):
    url = agent[0]
    async with Client(server.mcp) as client:
        question = await _call(client, "send_a2a_message", message="ask", agent_url=url)
        assert question.startswith("[task input-required] which env?")
        ids = _ids(question)
        answer = await _call(
            client, "send_a2a_message", message="prod", agent_url=url, **ids
        )
    assert answer.startswith("echo:\nprod")
    assert _ids(answer) == ids


@pytest.mark.asyncio
async def test_failed_task_surfaces_reason(agent):
    async with Client(server.mcp) as client:
        text = await _call(
            client, "send_a2a_message", message="fail", agent_url=agent[0]
        )
    assert text.startswith("[task failed] boom")


@pytest.mark.asyncio
async def test_progress_notifications_reach_mcp_client(agent):
    notes = []

    async def on_progress(progress, total, message):
        notes.append(message)

    async with Client(server.mcp) as client:
        await client.call_tool(
            "send_a2a_message",
            {"message": "hi", "agent_url": agent[0]},
            progress_callback=on_progress,
        )
    assert notes[-1] == "task completed"
    if agent[3]:
        assert "task working" in notes
