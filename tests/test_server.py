import json

import pytest

from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)

from a2a_mcp_bridge import server
from a2a_mcp_bridge.server import _apply_event, _extract_text, _ids_footer


def _message(*texts: str, **kwargs) -> Message:
    return Message(
        message_id="m1",
        role=Role.ROLE_AGENT,
        parts=[Part(text=t) for t in texts],
        **kwargs,
    )


def _artifact(artifact_id: str, *texts: str) -> Artifact:
    return Artifact(artifact_id=artifact_id, parts=[Part(text=t) for t in texts])


def _task(state, *artifacts: Artifact, message: Message | None = None, id="t1") -> Task:
    return Task(
        id=id,
        context_id="c1",
        status=TaskStatus(state=state, message=message),
        artifacts=artifacts,
    )


def _status_event(state, message: Message | None = None) -> StreamResponse:
    return StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id="t1",
            context_id="c1",
            status=TaskStatus(state=state, message=message),
        )
    )


def _artifact_event(artifact: Artifact, append: bool = False) -> StreamResponse:
    return StreamResponse(
        artifact_update=TaskArtifactUpdateEvent(
            task_id="t1", context_id="c1", artifact=artifact, append=append
        )
    )


def _fold(*events: StreamResponse) -> Task:
    task = None
    for event in events:
        task = _apply_event(task, event)
    return task


# --- _extract_text ---


def test_extract_text_from_message():
    assert _extract_text(_message("hello", "world")) == "hello\nworld"


def test_extract_text_joins_all_artifact_parts():
    task = _task(
        TaskState.TASK_STATE_COMPLETED,
        _artifact("a1", "draft"),
        _artifact("a2", "critique"),
    )
    assert _extract_text(task) == "draft\ncritique"


def test_extract_text_skips_non_text_parts():
    artifact = Artifact(
        artifact_id="a1",
        parts=[Part(url="https://example.com/x.png"), Part(text="caption")],
    )
    assert _extract_text(_task(TaskState.TASK_STATE_COMPLETED, artifact)) == "caption"


def test_extract_text_without_any_text_falls_back_to_readable_json():
    artifact = Artifact(artifact_id="a1", name="отчёт", parts=[Part(url="file:///x")])
    result = _extract_text(_task(TaskState.TASK_STATE_COMPLETED, artifact))
    assert json.loads(result)["id"] == "t1"
    assert "отчёт" in result


@pytest.mark.parametrize(
    "state, label",
    [
        (TaskState.TASK_STATE_FAILED, "failed"),
        (TaskState.TASK_STATE_INPUT_REQUIRED, "input-required"),
        (TaskState.TASK_STATE_AUTH_REQUIRED, "auth-required"),
        (TaskState.TASK_STATE_UNSPECIFIED, "unknown"),
    ],
)
def test_extract_text_surfaces_state_and_status_message(state, label):
    assert _extract_text(_task(state, message=_message("details"))) == (
        f"[task {label}] details"
    )
    assert _extract_text(_task(state)) == f"[task {label}]"


def test_extract_text_completed_task_prefers_artifacts_over_status_message():
    task = _task(
        TaskState.TASK_STATE_COMPLETED,
        _artifact("a1", "the answer"),
        message=_message("ignore me"),
    )
    assert _extract_text(task) == "the answer"


# --- _ids_footer ---


def test_ids_footer_with_both_ids():
    assert _ids_footer("t1", "c1") == "\n\n[a2a task_id=t1 context_id=c1]"


def test_ids_footer_omits_missing_ids():
    assert _ids_footer("t1", "") == "\n\n[a2a task_id=t1]"
    assert _ids_footer("", "") == ""


# --- _apply_event ---


def test_apply_event_builds_task_from_updates_without_snapshot():
    task = _fold(
        _status_event(TaskState.TASK_STATE_WORKING),
        _artifact_event(_artifact("a1", "answer")),
        _status_event(TaskState.TASK_STATE_COMPLETED),
    )
    assert (task.id, task.context_id) == ("t1", "c1")
    assert _extract_text(task) == "answer"


def test_apply_event_appends_chunks_to_matching_artifact():
    task = _fold(
        _artifact_event(_artifact("a1", "one")),
        _artifact_event(_artifact("a2", "other")),
        _artifact_event(_artifact("a1", "two"), append=True),
        _status_event(TaskState.TASK_STATE_COMPLETED),
    )
    assert _extract_text(task) == "one\ntwo\nother"


def test_apply_event_replaces_artifact_when_not_appending():
    task = _fold(
        _artifact_event(_artifact("a1", "partial")),
        _artifact_event(_artifact("a1", "final")),
        _status_event(TaskState.TASK_STATE_COMPLETED),
    )
    assert _extract_text(task) == "final"


def test_apply_event_keeps_append_for_unseen_artifact():
    task = _fold(
        _artifact_event(_artifact("a1", "orphan"), append=True),
        _status_event(TaskState.TASK_STATE_COMPLETED),
    )
    assert _extract_text(task) == "orphan"


# --- tools, against a fake A2A client ---


class _FakeA2AClient:
    """Stands in for the a2a-sdk Client: replays canned stream events (raising
    any Exception in the list mid-stream) and records what was sent."""

    def __init__(self, events=(), task=None):
        self._events = list(events)
        self._task = task
        self.sent = []
        self.queried = []

    async def send_message(self, request):
        self.sent.append(request.message)
        for event in self._events:
            if isinstance(event, Exception):
                raise event
            yield event

    async def get_task(self, request):
        self.queried.append(request)
        return self._task


@pytest.fixture
def use_client(monkeypatch):
    def install(client):
        async def create_client(agent_url, client_config=None):
            return client

        monkeypatch.setattr(server, "create_client", create_client)
        return client

    return install


def _completed() -> Task:
    return _task(TaskState.TASK_STATE_COMPLETED, _artifact("a1", "the answer"))


@pytest.mark.asyncio
async def test_send_message_appends_ids_footer(use_client):
    use_client(_FakeA2AClient([StreamResponse(task=_completed())]))
    result = await server.send_a2a_message("hi")
    assert result == "the answer\n\n[a2a task_id=t1 context_id=c1]"


@pytest.mark.asyncio
async def test_send_message_plain_message_reply(use_client):
    reply = _message("hello", context_id="c1")
    use_client(_FakeA2AClient([StreamResponse(message=reply)]))
    assert await server.send_a2a_message("hi") == "hello\n\n[a2a context_id=c1]"


@pytest.mark.asyncio
async def test_send_message_no_events_is_an_error(use_client):
    use_client(_FakeA2AClient())
    result = await server.send_a2a_message("hi")
    assert result == "A2A Error: agent returned no result"


@pytest.mark.asyncio
async def test_send_message_passes_continuation_ids(use_client):
    client = use_client(_FakeA2AClient([StreamResponse(task=_completed())]))
    await server.send_a2a_message("staging", task_id="t1", context_id="c1")
    (sent,) = client.sent
    assert (sent.task_id, sent.context_id) == ("t1", "c1")
    assert sent.role == Role.ROLE_USER
    assert [p.text for p in sent.parts] == ["staging"]


@pytest.mark.asyncio
async def test_send_message_fresh_call_has_no_ids(use_client):
    client = use_client(_FakeA2AClient([StreamResponse(task=_completed())]))
    await server.send_a2a_message("hi")
    (sent,) = client.sent
    assert (sent.task_id, sent.context_id) == ("", "")


@pytest.mark.asyncio
async def test_send_message_error_after_task_started_names_task_id(use_client):
    working = StreamResponse(task=_task(TaskState.TASK_STATE_WORKING, id="t9"))
    use_client(_FakeA2AClient([working, TimeoutError("read timed out")]))
    result = await server.send_a2a_message("hi")
    assert result.startswith("A2A Error: read timed out")
    assert "get_a2a_task" in result
    assert "task_id=t9" in result


@pytest.mark.asyncio
async def test_send_message_error_before_task_started_has_no_rescue_hint(use_client):
    use_client(_FakeA2AClient([ConnectionError("refused")]))
    assert await server.send_a2a_message("hi") == "A2A Error: refused"


@pytest.mark.asyncio
async def test_get_a2a_task_returns_text_and_footer(use_client):
    client = use_client(_FakeA2AClient(task=_completed()))
    result = await server.get_a2a_task("t1")
    assert result == "the answer\n\n[a2a task_id=t1 context_id=c1]"
    assert client.queried[0].id == "t1"
