"""Criterion: Role-based portal routing decided by server role (GET /api/me.role per seeded user)."""
from .conftest import auth_header


def test_org_admin_role(client, org_admin_token):
    r = client.get("/me", headers=auth_header(org_admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "Organization Admin"


def test_learner_role(client, learner_token):
    r = client.get("/me", headers=auth_header(learner_token))
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "Employee/Student"


def test_trainer_role(client, trainer_token):
    r = client.get("/me", headers=auth_header(trainer_token))
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "Trainer"
