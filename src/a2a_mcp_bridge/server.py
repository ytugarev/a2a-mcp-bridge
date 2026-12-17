# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=2.0.0,<3.0.0", "a2a-sdk>=1.1.0,<2.0.0", "httpx>=0.28.1"]
# ///
"""A2A <-> MCP bridge.

Exposes an A2A agent (e.g. a Google ADK `to_a2a` server) as MCP tools, so any
MCP client (Claude Desktop, etc.) can call it. Built directly on `a2a-sdk`
1.x, which picks the JSON-RPC dialect from the agent's card: A2A 1.0
(`SendMessage`, `SendStreamingMessage`, `GetTask`, ...) or, for agents that
still advertise 0.3, `message/send`, `message/stream`, `tasks/get`, ... .

Older community bridges (e.g. `a2a-mcp-server` on PyPI) predate `a2a-sdk` and
hardcode a draft-era method set (`tasks/send`, `tasks/sendSubscribe`, ...).
Against a modern A2A server those calls fail with JSON-RPC -32601 ("Method
not found") because the server has never heard of the old method names —
there's no version to bump, the dialect itself changed. This bridge avoids
that by using `a2a-sdk`'s own client, so it tracks the protocol the SDK
implements rather than a hand-copied snapshot of it.

Configure via environment variables (see README) or MCP client args.
"""

import asyncio
import os
import signal
import sys
import time

import httpx
from google.protobuf.json_format import MessageToJson
from mcp.server.mcpserver import Context, MCPServer

from a2a.client import ClientConfig, create_client
from a2a.helpers import get_text_parts, new_text_message
from a2a.types import (
    GetExtendedAgentCardRequest,
    GetTaskRequest,
    Message,
    Role,
    SendMessageRequest,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
)

__version__ = "0.2.1"

DEFAULT_AGENT_URL = os.environ.get("A2A_AGENT_URL", "http://localhost:8001")
TIMEOUT_SECONDS = float(os.environ.get("A2A_TIMEOUT_SECONDS", "300"))
HEARTBEAT_SECONDS = float(os.environ.get("A2A_HEARTBEAT_SECONDS", "15"))

mcp = MCPServer("a2a-mcp-bridge", version=__version__)


def _texts_from_parts(parts) -> list[str]:
    """Collect the text of every text part, skipping file/data parts.

    Some agent pipelines tag every text chunk with metadata (e.g.
    `adk_thought: True`) instead of marking one part as the "final answer",
    so this deliberately does not filter on part metadata -- it just takes
    every text part it finds.
    """
    return [text for text in get_text_parts(parts) if text]


def _dump(result: Task | Message) -> str:
    """Readable last resort for results without text.

    JSON rather than str(): protobuf's text format octal-escapes non-ASCII.
    """
    return MessageToJson(result, ensure_ascii=False)


def _state_name(task: Task) -> str:
    """Task state as its short A2A label, e.g. `input-required`."""
    if task.status.state == TaskState.TASK_STATE_UNSPECIFIED:
        return "unknown"
    name = TaskState.Name(task.status.state)
    return name.removeprefix("TASK_STATE_").lower().replace("_", "-")


def _apply_artifact_update(task: Task, event: TaskArtifactUpdateEvent) -> None:
    """Merge a streamed artifact chunk into the task.

    `append` extends the artifact with the same id; otherwise the event
    replaces it. An `append` for an artifact we never saw is kept as a new
    artifact, so a misbehaving agent doesn't cost us its text.
    """
    for artifact in task.artifacts:
        if artifact.artifact_id == event.artifact.artifact_id:
            if event.append:
                artifact.parts.extend(event.artifact.parts)
            else:
                artifact.CopyFrom(event.artifact)
            return
    task.artifacts.append(event.artifact)


def _apply_event(task: Task | None, event: StreamResponse) -> Task:
    """Fold a task-related stream event into the task built up so far.

    The 1.x SDK client yields raw events (a task snapshot, then status and
    artifact updates) and leaves assembling the final task to the caller.
    Returns a new Task when there is none yet or the event is a snapshot.
    """
    if event.HasField("task"):
        return event.task
    is_status = event.HasField("status_update")
    update = event.status_update if is_status else event.artifact_update
    if task is None:
        task = Task(id=update.task_id, context_id=update.context_id)
    if is_status:
        task.status.CopyFrom(update.status)
    else:
        _apply_artifact_update(task, update)
    return task


def _extract_text(result: Task | Message) -> str:
    """Pull the meaningful text out of an agent's result.

    For a Task, artifacts hold the answer on success -- but on `failed` /
    `input-required` (and other states that produce no artifact) the relevant
    text lives in `task.status.message` (the failure reason or the agent's
    follow-up question). We check artifacts first, then fall back to the
    status message, so those states surface as legible text instead of a raw
    object dump. States other than `completed` are prefixed so the caller can
    tell an answer from an error.
    """
    if isinstance(result, Message):
        return "\n".join(_texts_from_parts(result.parts)) or _dump(result)

    texts = [t for a in result.artifacts for t in _texts_from_parts(a.parts)]
    if not texts:
        texts = _texts_from_parts(result.status.message.parts)

    body = "\n".join(texts)
    state = _state_name(result)
    if state != "completed":
        return f"[task {state}] {body}".rstrip()
    return body or _dump(result)


def _ids_footer(task_id: str | None, context_id: str | None) -> str:
    """Trailing line carrying the ids needed to continue or check on a task.

    Appended to every response that involved a task, so the MCP client can
    pass the ids back (send_a2a_message task_id/context_id, get_a2a_task)
    without the bridge holding any state between calls.
    """
    fields = " ".join(
        f"{key}={value}"
        for key, value in (("task_id", task_id), ("context_id", context_id))
        if value
    )
    return f"\n\n[a2a {fields}]" if fields else ""


@mcp.tool()
async def get_agent_card(agent_url: str = DEFAULT_AGENT_URL) -> str:
    """Fetch capabilities (name, description, skills) of an A2A agent."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as httpx_client:
            config = ClientConfig(streaming=False, httpx_client=httpx_client)
            client = await create_client(agent_url, client_config=config)
            card = await client.get_extended_agent_card(GetExtendedAgentCardRequest())
            skills = ", ".join(s.name for s in card.skills) if card.skills else "None"
            return f"Agent Name: {card.name}\nDescription: {card.description}\nSkills: {skills}"
    except Exception as e:
        return f"Connection failed: {e}"


@mcp.tool()
async def send_a2a_message(
    message: str,
    agent_url: str = DEFAULT_AGENT_URL,
    task_id: str | None = None,
    context_id: str | None = None,
    ctx: Context | None = None,
) -> str:
    """Send a message to an A2A agent and return its final text response.

    The response ends with an `[a2a task_id=... context_id=...]` line. To
    continue the same conversation -- in particular to answer a
    `[task input-required]` question -- pass those ids back via the
    `task_id` / `context_id` arguments on the next call; omitting them
    starts a fresh task.

    Long-running agent pipelines are expected: progress notifications are
    emitted while the task runs, so tune A2A_TIMEOUT_SECONDS rather than
    treating a slow response as a hang. If the call does time out after the
    task started, the error names the task_id -- the task keeps running
    server-side and get_a2a_task can retrieve its result.
    """
    start = time.monotonic()
    last_state = "sending message"

    async def report(note: str) -> None:
        # Progress is best-effort: a failed notification must not kill the
        # in-flight A2A call. The SDK no-ops when the client sent no
        # progressToken.
        if ctx is None:
            return
        try:
            await ctx.report_progress(time.monotonic() - start, None, note)
        except Exception:
            pass

    async def heartbeat() -> None:
        # Keeps MCP client tool-call timeouts alive while the agent is
        # silent between A2A events.
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            await report(f"{last_state} ({int(time.monotonic() - start)}s elapsed)")

    seen_task: Task | None = None
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as httpx_client:
            # streaming=True streams when the agent's card advertises it (each
            # SSE event also resets the httpx read timeout); the SDK falls
            # back to a blocking send otherwise.
            config = ClientConfig(streaming=True, httpx_client=httpx_client)
            client = await create_client(agent_url, client_config=config)
            request = SendMessageRequest(
                message=new_text_message(
                    message,
                    task_id=task_id,
                    context_id=context_id,
                    role=Role.ROLE_USER,
                )
            )

            heartbeat_task = asyncio.create_task(heartbeat())
            try:
                reply: Message | None = None
                async for event in client.send_message(request):
                    if event.HasField("message"):
                        reply = event.message
                        continue
                    seen_task = _apply_event(seen_task, event)
                    last_state = f"task {_state_name(seen_task)}"
                    await report(last_state)
            finally:
                heartbeat_task.cancel()

            if reply is not None:
                footer = _ids_footer(reply.task_id, reply.context_id)
                return _extract_text(reply) + footer
            if seen_task is not None:
                footer = _ids_footer(seen_task.id, seen_task.context_id)
                return _extract_text(seen_task) + footer
            return "A2A Error: agent returned no result"
    except Exception as e:
        rescue = ""
        if seen_task is not None:
            rescue = (
                f" -- the task may still be running server-side; check it with"
                f" get_a2a_task (task_id={seen_task.id})"
            )
        return f"A2A Error: {e}{rescue}"


@mcp.tool()
async def get_a2a_task(task_id: str, agent_url: str = DEFAULT_AGENT_URL) -> str:
    """Fetch the current state and result of a previously started A2A task.

    Use this when send_a2a_message timed out or errored after the task had
    already started: the task keeps running server-side, and this retrieves
    its status and any output by the task_id from the error message or the
    `[a2a ...]` response footer.
    """
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as httpx_client:
            config = ClientConfig(streaming=False, httpx_client=httpx_client)
            client = await create_client(agent_url, client_config=config)
            task = await client.get_task(GetTaskRequest(id=task_id))
            return _extract_text(task) + _ids_footer(task.id, task.context_id)
    except Exception as e:
        return f"A2A Error: {e}"


def main() -> None:
    # MCP clients talk to us over a pipe, so a terminal on stdin means someone
    # started the bridge by hand. stderr only: stdout carries the protocol.
    if sys.stdin.isatty():
        print(
            f"a2a-mcp-bridge {__version__} is running and waiting for an MCP client.\n"
            "It is normally started by the client (e.g. Claude Desktop), not by hand;\n"
            "see https://github.com/ytugarev/a2a-mcp-bridge#configure\n"
            "Press Ctrl+C to stop.",
            file=sys.stderr,
            flush=True,
        )
    # Let Ctrl+C end the process directly. Python's own handling waits for the
    # SDK's stdin reader, which stays blocked until the user presses Enter.
    # Safe because the bridge holds no state that needs cleaning up.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
