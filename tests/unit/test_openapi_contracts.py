from app.main import create_app

LIVE_FRONTEND_ENDPOINTS: set[tuple[str, str]] = {
    # Auth (7)
    ("post", "/api/v1/auth/register"),
    ("post", "/api/v1/auth/login"),
    ("post", "/api/v1/auth/refresh"),
    ("get", "/api/v1/auth/me"),
    ("post", "/api/v1/auth/logout"),
    ("patch", "/api/v1/auth/users/roles"),
    ("get", "/api/v1/auth/users"),
    # Projects (6)
    ("post", "/api/v1/projects"),
    ("get", "/api/v1/projects"),
    ("get", "/api/v1/projects/{project_id}"),
    ("get", "/api/v1/projects/{project_id}/assignments"),
    ("post", "/api/v1/projects/{project_id}/assignments"),
    ("delete", "/api/v1/projects/{project_id}/assignments/{assignment_id}"),
    # Dictionaries (2)
    ("get", "/api/v1/dictionaries/project-types"),
    ("get", "/api/v1/dictionaries/equipment-types"),
    # Schedules (7)
    ("post", "/api/v1/projects/{project_id}/schedules/apply-template"),
    ("get", "/api/v1/projects/{project_id}/schedules"),
    ("put", "/api/v1/projects/{project_id}/schedules/bulk-sync"),
    ("post", "/api/v1/projects/{project_id}/schedules/confirm"),
    ("post", "/api/v1/projects/{project_id}/schedules/{schedule_id}/start"),
    ("post", "/api/v1/projects/{project_id}/schedules/{schedule_id}/complete-early"),
    ("post", "/api/v1/projects/{project_id}/schedules/cascade-shift"),
    # Alerts (3)
    ("get", "/api/v1/alerts"),
    ("get", "/api/v1/alerts/active"),
    ("post", "/api/v1/alerts/{alert_id}/resolve"),
    # Special statuses (3)
    ("get", "/api/v1/special-statuses/projects/{project_id}/current"),
    ("post", "/api/v1/special-statuses/windows/{window_id}/close"),
    ("post", "/api/v1/special-statuses/windows/{window_id}/orange-report"),
    # Monitoring (5)
    ("get", "/api/v1/projects/{project_id}/cameras"),
    ("post", "/api/v1/projects/{project_id}/cameras"),
    ("patch", "/api/v1/cameras/{camera_id}"),
    ("delete", "/api/v1/cameras/{camera_id}"),
    ("get", "/api/v1/projects/{project_id}/cameras/snapshots"),
    # Analytics (1)
    ("get", "/api/v1/projects/{project_id}/live-summary"),
}

KEPT_PRODUCT_ENDPOINTS: set[tuple[str, str]] = {
    ("post", "/api/v1/auth/logout-all"),
    ("patch", "/api/v1/projects/{project_id}"),
    ("get", "/api/v1/projects/{project_id}/settings"),
    ("put", "/api/v1/projects/{project_id}/settings"),
    ("get", "/api/v1/dictionaries/system-settings"),
    ("put", "/api/v1/dictionaries/system-settings"),
    ("get", "/api/v1/special-statuses/projects/{project_id}/orange-reports"),
    ("get", "/api/v1/projects/{project_id}/interval-analytics"),
    ("get", "/api/v1/monitoring/worker-config"),
    ("put", "/api/v1/monitoring/worker-config"),
    ("get", "/api/v1/analytics/department-overview"),
    ("get", "/api/v1/projects/{project_id}/audit-trail"),
}

INFRA_ENDPOINTS: set[tuple[str, str]] = {
    ("get", "/health"),
}

REMOVED_LEGACY_ENDPOINTS: set[tuple[str, str]] = {
    # 7 worker legacy endpoints
    ("post", "/api/v1/alerts/trigger"),
    ("post", "/api/v1/alerts/check-escalations"),
    ("post", "/api/v1/cameras/{camera_id}/frames/upload"),
    ("post", "/api/v1/cameras/{camera_id}/frames"),
    ("patch", "/api/v1/frames/{frame_id}/detection"),
    ("post", "/api/v1/monitoring/interval-analytics"),
    ("get", "/api/v1/projects/{project_id}/schedules/current-requirements"),
    # 3 redundant/broken product endpoints
    ("get", "/api/v1/projects/{project_id}/frames"),
    ("patch", "/api/v1/frames/{frame_id}/evidence"),
    ("get", "/api/v1/dictionaries/stage-templates"),
}


def _collect_openapi_operations() -> set[tuple[str, str]]:
    app_instance = create_app(enable_scheduler=False, check_db_on_startup=False)
    schema = app_instance.openapi()
    ops: set[tuple[str, str]] = set()
    for path, methods in schema["paths"].items():
        for method in methods:
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                ops.add((method.lower(), path))
    return ops


def test_all_34_live_frontend_endpoints_are_preserved():
    assert len(LIVE_FRONTEND_ENDPOINTS) == 34
    actual = _collect_openapi_operations()
    missing = LIVE_FRONTEND_ENDPOINTS - actual
    assert not missing, f"Broken fruit-react contract! Missing endpoints: {sorted(missing)}"


def test_removed_legacy_endpoints_are_absent():
    assert len(REMOVED_LEGACY_ENDPOINTS) == 10
    actual = _collect_openapi_operations()
    still_present = REMOVED_LEGACY_ENDPOINTS & actual
    assert not still_present, f"Legacy endpoints should be removed: {sorted(still_present)}"


def test_exact_api_surface_matches_expected_endpoints():
    actual = _collect_openapi_operations()
    expected = LIVE_FRONTEND_ENDPOINTS | KEPT_PRODUCT_ENDPOINTS | INFRA_ENDPOINTS
    assert len(expected) == 47
    assert actual == expected
