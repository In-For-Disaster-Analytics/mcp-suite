from __future__ import annotations

import json

import pytest

from conftest import EM, TOKEN, build_tools, make_settings, writes

STEPS = [{"position": 1, "etl_process_id": "p:ingest",
          "wires": [{"to": {"input": 0}, "from": {"flow_input": "corpus"}}]}]
INPUTS = [{"key": "corpus", "label": "Documents", "standard_variable": "sv:text", "format": "folder"}]
PROPOSE = f"{EM}/adapter/flows/propose"


@pytest.fixture
def wt():
    return build_tools(make_settings(tapis_token=TOKEN))


def sent(rsps):
    return json.loads(writes(rsps)[0].request.body)


def test_want_asks_what_produces_a_result_with_no_flow(wt, rsps):
    answer = {"produces": [{"piece": "p:dislocation", "inputs": [{"input": 0, "met": False}]}], "cut": False}
    rsps.post(PROPOSE, json=answer)
    out = wt["propose_for_flow"](want={"standard_variable_uri": "sv:count", "format": "csv", "label": "x"})
    assert out == answer
    assert sent(rsps) == {"inputs": [], "steps": [], "outputs": [],
                          "purpose": {"contract": {"standard_variable_uri": "sv:count", "format": "csv"}},
                          "max_chain": 3, "max_results": 20}
    assert writes(rsps)[0].request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_feed_asks_about_an_input_of_the_flow_so_far(wt, rsps):
    rsps.post(PROPOSE, json={"direct": [], "chains": []})
    wt["propose_for_flow"](feed={"step": 1, "input": 0}, steps=STEPS, inputs=INPUTS, max_chain=2)
    body = sent(rsps)
    assert body["purpose"] == {"step": 1, "input": 0}
    assert body["inputs"] == [{"id": "corpus", "contract": {"standard_variable_uri": "sv:text", "format": "folder"}}]
    assert body["steps"][0]["etl_process_id"] == "p:ingest" and body["max_chain"] == 2


def test_take_asks_which_pieces_take_an_output(wt, rsps):
    rsps.post(PROPOSE, json={"next": []})
    wt["propose_for_flow"](take={"step": 1, "output": 0}, steps=STEPS)
    assert sent(rsps)["purpose"] == {"step": 1, "output": 0}


@pytest.mark.parametrize("kwargs,fragment", [
    ({}, "exactly one of want, feed or take"),
    ({"want": {"standard_variable_uri": "a"}, "take": {"step": 1, "output": 0}}, "exactly one"),
    ({"want": {"format": "csv"}}, "standard_variable_uri is required"),
    ({"feed": {"step": 1, "input": 0}}, "give the flow's steps"),
    ({"feed": {"step": "1", "input": 0}, "steps": STEPS}, "whole numbers step and input"),
    ({"want": {"standard_variable_uri": "a"}, "max_chain": 9}, "max_chain must be 1 to 3"),
])
def test_bad_questions_send_nothing(wt, rsps, kwargs, fragment):
    out = wt["propose_for_flow"](**kwargs)
    assert out["error"] == "validation_failed"
    assert any(fragment in e for e in out["errors"]), out["errors"]
    assert len(rsps.calls) == 0


def test_adapter_errors_come_back(wt, rsps):
    rsps.post(PROPOSE, status=401, json={"detail": {"code": "TAPIS_AUTH_REQUIRED"}})
    out = wt["propose_for_flow"](want={"standard_variable_uri": "a"})
    assert out.get("error") and "401" in json.dumps(out)
