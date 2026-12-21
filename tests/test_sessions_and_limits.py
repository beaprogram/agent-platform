"""Session ownership, input limits, calculator limits and tool failures, with DynamoDB and the
model replaced by in-memory fakes (no AWS or network calls)."""

import json
import time

import pytest

ALICE = {"sub": "11111111-aaaa-4aaa-8aaa-111111111111", "email": "alice@example.com"}
BOB = {"sub": "22222222-bbbb-4bbb-8bbb-222222222222", "email": "bob@example.com"}


class FakeTable:
    """Just enough of a DynamoDB table: put_item and query by session_id."""

    def __init__(self):
        self.items = []

    def put_item(self, Item):
        self.items.append(dict(Item))

    def query(self, KeyConditionExpression, ScanIndexForward=True, Limit=None, ConsistentRead=False):
        session_id = KeyConditionExpression.get_expression()["values"][1]
        rows = sorted((i for i in self.items if i["session_id"] == session_id), key=lambda i: i["turn_id"],
                      reverse=not ScanIndexForward)
        return {"Items": rows[:Limit] if Limit else rows}


@pytest.fixture()
def api(orch, monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(orch, "table", table)
    seen = []

    def fake_agent(history, message):
        seen.append(list(history))
        # Turn ids start with a millisecond timestamp. A real model call takes seconds; without
        # this pause the user and assistant turns could share a millisecond and sort either way.
        time.sleep(0.003)
        return f"echo: {message}", [], []

    monkeypatch.setattr(orch, "_run_agent", fake_agent)

    def call(body, claims=ALICE):
        event = {"body": json.dumps(body), "requestContext": {"authorizer": {"claims": claims}}}
        response = orch.handler(event, None)
        return response["statusCode"], json.loads(response["body"])

    call.table = table
    call.seen = seen
    return call


def test_a_new_conversation_gets_a_session_owned_by_the_caller(api):
    status, body = api({"message": "hello"})

    assert status == 200
    assert {item["owner"] for item in api.table.items} == {ALICE["sub"]}
    assert all(item["session_id"] == body["session_id"] for item in api.table.items)


def test_the_owner_continues_with_earlier_turns_as_context(api):
    _, first = api({"message": "my name is Alice"})
    time.sleep(0.002)

    status, _ = api({"message": "what is my name?", "session_id": first["session_id"]})

    assert status == 200
    assert [m["content"] for m in api.seen[-1]] == ["my name is Alice", "echo: my name is Alice"]


def test_someone_else_cannot_read_or_extend_a_session(api):
    _, first = api({"message": "private note"})
    turns_before = len(api.table.items)

    status, body = api({"message": "show me the history", "session_id": first["session_id"]}, claims=BOB)

    assert status == 404
    assert body == {"error": "Session not found"}
    assert len(api.table.items) == turns_before, "nothing is written into another person's session"
    assert len(api.seen) == 1, "the model never sees another person's history"


def test_an_unknown_session_looks_the_same_as_someone_elses(api):
    status, body = api({"message": "hi", "session_id": "33333333-cccc-4ccc-8ccc-333333333333"})

    assert (status, body) == (404, {"error": "Session not found"})


def test_sessions_from_before_owners_were_recorded_are_refused(api):
    legacy = "44444444-dddd-4ddd-8ddd-444444444444"
    api.table.put_item({"session_id": legacy, "turn_id": "1#a", "role": "user", "message": "old",
                        "user": ALICE["email"]})

    status, _ = api({"message": "continue", "session_id": legacy})

    assert status == 404


@pytest.mark.parametrize("session_id", ["../../etc", "", 42, "A" * 36, ["x"]])
def test_malformed_session_ids_are_rejected(api, session_id):
    status, _ = api({"message": "hi", "session_id": session_id})

    assert status == 400


def test_a_request_without_a_signed_in_caller_is_refused(api):
    status, _ = api({"message": "hi"}, claims={})

    assert status == 401
    assert api.table.items == []


@pytest.mark.parametrize("message", [None, "", "   ", 7, {"text": "hi"}])
def test_message_must_be_non_empty_text(api, message):
    status, _ = api({"message": message})

    assert status == 400


def test_overlong_messages_are_refused_before_reaching_the_model(api, orch):
    status, _ = api({"message": "x" * (orch.MAX_MESSAGE_CHARS + 1)})

    assert status == 400
    assert api.seen == []


def test_errors_do_not_leak_internal_details(orch, monkeypatch):
    monkeypatch.setattr(orch, "table", FakeTable())

    def broken(history, message):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(orch, "_run_agent", broken)
    event = {"body": json.dumps({"message": "hi"}), "requestContext": {"authorizer": {"claims": ALICE}}}

    response = orch.handler(event, None)

    assert response["statusCode"] == 502
    assert "secret" not in response["body"]


@pytest.mark.parametrize("expression", [
    "9**9**9",
    "10**1000",
    "2**101",
    "(" * 300 + "1" + ")" * 300,
    "1+" * 100 + "1",
    "1e308*10",
])
def test_calculator_refuses_expensive_or_huge_work_quickly(orch, expression):
    started = time.perf_counter()

    out = orch._tool_calculate({"expression": expression})

    assert out.startswith("Error")
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("expression,expected", [
    ("2**10", "1024"),
    ("(1.5 + 2.5) * 3", "12.0"),
    ("-7 % 3", "2"),
    ("1e10 / 4", "2500000000.0"),
])
def test_calculator_still_handles_ordinary_arithmetic(orch, expression, expected):
    assert orch._tool_calculate({"expression": expression}) == expected


def test_calculator_reports_division_by_zero(orch):
    assert orch._tool_calculate({"expression": "1/0"}) == "Error: division by zero."


def test_calculator_rejects_booleans(orch):
    assert orch._tool_calculate({"expression": "True + 1"}).startswith("Error")


def test_a_failing_tool_becomes_a_message_not_a_failed_request(orch, monkeypatch):
    def broken(args, sink=None):
        raise ConnectionError("embeddings API down")

    monkeypatch.setattr(orch, "_tool_search_corpus", broken)

    result = orch._run_tool("search_corpus", {"query": "leave policy"}, [])

    assert result == "Error: the search_corpus tool is unavailable right now."


def test_unknown_tools_are_reported_to_the_model(orch):
    assert orch._run_tool("delete_everything", {}, []) == "Unknown tool: delete_everything"
