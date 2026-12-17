"""Criterion: Existing Course API compatibility — list requires auth, write forbidden for learners."""
from .conftest import auth_header


def test_courses_requires_token(client):
    r = client.get("/courses")
    assert r.status_code == 401, r.text


def test_courses_list_with_valid_token(client, org_admin_token):
    r = client.get("/courses", headers=auth_header(org_admin_token))
    assert r.status_code == 200, r.text
    courses = r.json()
    assert len(courses) >= 10, f"expected >=10 seeded courses, got {len(courses)}"


def test_course_write_forbidden_for_learner(client, learner_token):
    r = client.post("/courses", headers=auth_header(learner_token), json={
        "id": "tscheck-course-forbidden", "name": "TEST_ Forbidden Course", "description": "x",
        "category": "General", "instructor": "x", "duration": "1h", "difficulty": "Beginner",
        "status": "Draft", "gradient": "from-indigo-500 to-blue-500",
    })
    assert r.status_code == 403, r.text
