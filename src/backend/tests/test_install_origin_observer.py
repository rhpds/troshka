"""The OCP install monitor must let the backend sign origin checkpoints.

The operator gates destructive boot steps behind a signed checkpoint issued by
the backend, and ``schedule()`` was previously only reachable at KubeVirt deploy
completion / quota enforcement — long before the agent ISO boots. The install
monitor now schedules an observer while it runs.
"""


def test_install_monitor_schedules_origin_observer_throttled(monkeypatch):
    from app.services import deploy_service
    from app.services import native_origin_checkpoints as checkpoints

    calls = []
    monkeypatch.setattr(
        checkpoints, "schedule", lambda project_id: calls.append(project_id)
    )

    last = deploy_service._schedule_install_origin_observer("p1", 0.0, 1000.0)
    assert calls == ["p1"]
    assert last == 1000.0

    # Within the interval: no extra work (the monitor polls every ~15s).
    throttled = deploy_service._schedule_install_origin_observer("p1", last, 1010.0)
    assert calls == ["p1"]
    assert throttled == last

    deploy_service._schedule_install_origin_observer("p1", throttled, 1070.0)
    assert calls == ["p1", "p1"]


def test_origin_observer_failure_never_breaks_the_install_monitor(monkeypatch):
    from app.services import deploy_service
    from app.services import native_origin_checkpoints as checkpoints

    def boom(_project_id):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(checkpoints, "schedule", boom)
    assert deploy_service._schedule_install_origin_observer("p1", 0.0, 1000.0) == 1000.0


def test_install_observer_is_scheduled_for_any_running_project(monkeypatch):
    """Regression shape: the helper is project-scoped, not cluster/kind-scoped."""
    from app.services import deploy_service
    from app.services import native_origin_checkpoints as checkpoints

    calls = []
    monkeypatch.setattr(
        checkpoints, "schedule", lambda project_id: calls.append(project_id)
    )
    deploy_service._schedule_install_origin_observer("1951f349", 0.0, 1000.0)
    assert calls == ["1951f349"]
