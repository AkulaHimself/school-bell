"""Управление доступом: пользователи, роли, матрица прав, защита последнего администратора."""
from httpx import AsyncClient

from conftest import PASSWORD, Harness

ADMIN_ID = 1


async def role(ready: Harness, key: str) -> dict:
    return next(r for r in (await ready.api("GET", "/api/roles"))[1] if r["key"] == key)


async def test_users_crud(ready: Harness):
    duty = await role(ready, "duty")
    status, user = await ready.api("POST", "/api/users", json={
        "username": "ivanov", "password": PASSWORD, "full_name": "Иванов И.И.", "role_id": duty["id"]})
    assert status == 201 and user["role"]["key"] == "duty" and "password" not in user
    status, body = await ready.api("POST", "/api/users", json={
        "username": "ivanov", "password": PASSWORD, "role_id": duty["id"]})
    assert status == 409 and body["detail"]["code"] == "duplicate"
    status, body = await ready.api("POST", "/api/users", json={"username": "x", "password": PASSWORD, "role_id": 1})
    assert status == 422
    status, body = await ready.api("POST", "/api/users", json={"username": "nopass", "role_id": duty["id"]})
    assert status == 400 and body["detail"]["code"] == "no_password"
    status, user = await ready.api("PUT", f"/api/users/{user['id']}", json={
        "username": "ivanov2", "full_name": "Иванов И.И. (завуч)", "role_id": duty["id"], "enabled": False})
    assert status == 200 and user["username"] == "ivanov2" and user["enabled"] is False
    # заблокированный пользователь не входит
    await ready.api("POST", "/api/auth/logout")
    status, _ = await ready.api("POST", "/api/auth/login", json={"username": "ivanov2", "password": PASSWORD})
    assert status == 401
    await ready.api("POST", "/api/auth/login", json={"username": "admin", "password": PASSWORD})
    status, _ = await ready.api("DELETE", f"/api/users/{user['id']}")
    assert status == 200
    assert (await ready.api("GET", "/api/users"))[1].__len__() == 1


async def test_last_admin_is_protected(ready: Harness):
    duty = await role(ready, "duty")
    admin = (await ready.api("GET", "/api/users"))[1][0]
    assert admin["role"]["key"] == "admin"
    status, body = await ready.api("DELETE", f"/api/users/{admin['id']}")
    assert status == 409 and body["detail"]["code"] == "self"
    status, body = await ready.api("PUT", f"/api/users/{admin['id']}", json={
        "username": "admin", "full_name": "", "role_id": duty["id"], "enabled": True})
    assert status == 409 and body["detail"]["code"] == "last_admin"
    status, body = await ready.api("PUT", f"/api/users/{admin['id']}", json={
        "username": "admin", "full_name": "", "role_id": admin["role"]["id"], "enabled": False})
    assert status == 409 and body["detail"]["code"] == "last_admin"
    # появился второй администратор — первого можно «понизить»
    _, second = await ready.api("POST", "/api/users", json={
        "username": "admin2", "password": PASSWORD, "role_id": admin["role"]["id"]})
    status, body = await ready.api("PUT", f"/api/users/{admin['id']}", json={
        "username": "admin", "full_name": "", "role_id": duty["id"], "enabled": True})
    assert status == 200 and body["role"]["key"] == "duty"


async def test_roles_crud_and_matrix(ready: Harness):
    status, body = await ready.api("POST", "/api/roles", json={
        "key": "viewer", "name": "Наблюдатель", "description": "Только смотрит", "permissions": ["dashboard.view"]})
    assert status == 201 and body["permissions"] == ["dashboard.view"]
    status, body = await ready.api("POST", "/api/roles", json={
        "key": "bad", "name": "Плохая", "permissions": ["nonexistent.right"]})
    assert status == 422
    status, body = await ready.api("POST", "/api/roles", json={"key": "viewer", "name": "Дубль", "permissions": []})
    assert status == 409
    viewer = (await ready.api("GET", "/api/roles"))[1][-1]
    status, body = await ready.api("PUT", f"/api/roles/{viewer['id']}", json={
        "key": "viewer", "name": "Завуч", "description": "Календарь и шаблоны",
        "permissions": ["dashboard.view", "calendar.view", "calendar.edit", "templates.view", "templates.edit"]})
    assert status == 200 and body["name"] == "Завуч" and len(body["permissions"]) == 5
    assert (await ready.api("GET", "/api/roles"))[1][-1]["users"] == 0


async def test_role_permissions_take_effect(ready: Harness):
    """Права меняются сразу, без перезахода пользователя."""
    _, role = await ready.api("POST", "/api/roles", json={
        "key": "temp", "name": "Временная", "description": "", "permissions": ["dashboard.view"]})
    await ready.api("POST", "/api/users", json={
        "username": "temp", "password": PASSWORD, "role_id": role["id"]})
    async with AsyncClient(transport=ready.extra["transport"], base_url="http://test") as viewer:
        assert (await viewer.post("/api/auth/login", json={"username": "temp", "password": PASSWORD})).status_code == 200
        assert (await viewer.get("/api/dashboard")).status_code == 200
        assert (await viewer.post("/api/templates", json={"name": "X", "events": []})).status_code == 403
        # администратор расширяет права роли — пользователь ничего не перезаходит
        status, _ = await ready.api("PUT", f"/api/roles/{role['id']}", json={
            "key": "temp", "name": "Временная", "description": "", "permissions": ["dashboard.view", "templates.edit"]})
        assert status == 200
        assert (await viewer.post("/api/templates", json={"name": "X", "events": []})).status_code == 201
        assert (await viewer.get("/api/settings")).status_code == 403


async def test_system_roles_are_fixed(ready: Harness):
    admin_role = await role(ready, "admin")
    status, body = await ready.api("PUT", f"/api/roles/{admin_role['id']}", json={
        "key": "admin", "name": "Администратор", "permissions": ["dashboard.view"]})
    assert status == 409 and body["detail"]["code"] == "fixed_admin"
    status, body = await ready.api("DELETE", f"/api/roles/{admin_role['id']}")
    assert status == 409 and body["detail"]["code"] == "system_role"
    _, custom = await ready.api("POST", "/api/roles", json={"key": "chief", "name": "Завуч", "permissions": []})
    await ready.api("POST", "/api/users", json={
        "username": "chief", "password": PASSWORD, "role_id": custom["id"]})
    status, body = await ready.api("DELETE", f"/api/roles/{custom['id']}")
    assert status == 409 and body["detail"]["code"] == "in_use"


async def test_role_management_needs_right(ready: Harness):
    duty = await role(ready, "duty")
    await ready.api("POST", "/api/users", json={
        "username": "dutyuser", "password": PASSWORD, "role_id": duty["id"]})
    await ready.api("POST", "/api/auth/logout")
    await ready.api("POST", "/api/auth/login", json={"username": "dutyuser", "password": PASSWORD})
    assert (await ready.api("GET", "/api/users"))[0] == 403
    assert (await ready.api("GET", "/api/roles"))[0] == 403
    assert (await ready.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": True}))[0] == 200
