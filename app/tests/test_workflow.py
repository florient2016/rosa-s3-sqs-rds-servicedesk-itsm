import pytest

import workflow as wf


@pytest.mark.parametrize("impact, urgency, expected", [(1, 1, "P1"), (1, 3, "P3"), (2, 2, "P3"), (3, 3, "P4"),
                                                       ("2", "1", "P2")])
def test_priority_matrix(impact, urgency, expected):
    assert wf.priority(impact, urgency) == expected


@pytest.mark.parametrize("impact, urgency", [(0, 1), (4, 1), ("x", 1), (None, 2)])
def test_priority_refuses_bad_values(impact, urgency):
    with pytest.raises(ValueError):
        wf.priority(impact, urgency)


def test_agent_can_follow_the_life_cycle():
    wf.check_transition(wf.NEW, wf.IN_PROGRESS, wf.AGENT, False)
    wf.check_transition(wf.IN_PROGRESS, wf.WAITING, wf.AGENT, False)
    wf.check_transition(wf.WAITING, wf.RESOLVED, wf.AGENT, False, note="reinstalled")


def test_resolution_needs_a_note():
    with pytest.raises(wf.WorkflowError) as err:
        wf.check_transition(wf.IN_PROGRESS, wf.RESOLVED, wf.AGENT, False, note="  ")
    assert err.value.http_status == 400


def test_closed_is_final():
    with pytest.raises(wf.WorkflowError) as err:
        wf.check_transition(wf.CLOSED, wf.IN_PROGRESS, wf.MANAGER, False)
    assert err.value.http_status == 409


def test_requester_rights():
    wf.check_transition(wf.RESOLVED, wf.IN_PROGRESS, wf.REQUESTER, True)   # reopen his ticket
    wf.check_transition(wf.RESOLVED, wf.CLOSED, wf.REQUESTER, True)        # confirm
    with pytest.raises(wf.WorkflowError) as err:
        wf.check_transition(wf.IN_PROGRESS, wf.RESOLVED, wf.REQUESTER, True, note="fini")
    assert err.value.http_status == 403
    with pytest.raises(wf.WorkflowError):
        wf.check_transition(wf.RESOLVED, wf.CLOSED, wf.REQUESTER, False)   # not his ticket


def test_allowed_transitions():
    assert wf.allowed_transitions(wf.RESOLVED, wf.REQUESTER, True) == [wf.IN_PROGRESS, wf.CLOSED]
    assert wf.allowed_transitions(wf.IN_PROGRESS, wf.REQUESTER, True) == []
    assert wf.allowed_transitions(wf.NEW, wf.AGENT, False) == [wf.ASSIGNED, wf.IN_PROGRESS, wf.WAITING, wf.RESOLVED,
                                                            wf.CANCELLED]


def test_visibility_and_first_response():
    assert wf.can_view(wf.AGENT, 1, 2) and wf.can_view(wf.REQUESTER, 2, 2)
    assert not wf.can_view(wf.REQUESTER, 1, 2)
    assert wf.counts_as_first_response(wf.AGENT, True)
    assert not wf.counts_as_first_response(wf.AGENT, False)      # an internal note is not an answer
    assert not wf.counts_as_first_response(wf.REQUESTER, True)
