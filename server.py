import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, APIRouter
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List
import uuid
from datetime import datetime


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
from lib.db import client, db, ensure_indexes


# Startup runs before the yield, shutdown after it. Add your own setup/teardown here.
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.index_task = asyncio.create_task(ensure_indexes())  # background: a big index build must not block boot
    from lib.seed import seed_phase1
    await seed_phase1()
    yield
    client.close()


# Create the main app without a prefix
app = FastAPI(lifespan=lifespan)

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")


# Define Models
class StatusCheck(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    client_name: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)

class StatusCheckCreate(BaseModel):
    client_name: str

# Add your routes to the router instead of directly to app
@api_router.get("/")
async def root():
    return {"message": "Hello World"}

@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    status_dict = input.model_dump()
    status_obj = StatusCheck(**status_dict)
    _ = await db.status_checks.insert_one(status_obj.model_dump())
    return status_obj

@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    status_checks = await db.status_checks.find().to_list(1000)
    return [StatusCheck(**status_check) for status_check in status_checks]

from routers.courses import router as courses_router  # noqa: E402
from routers.identity import router as identity_router  # noqa: E402
from routers.orgs import router as orgs_router  # noqa: E402
from routers.groups import router as groups_router  # noqa: E402
from routers.course_categories import router as course_categories_router  # noqa: E402
from routers.enrollments import router as enrollments_router  # noqa: E402
from routers.content import router as content_router  # noqa: E402
from routers.files import router as files_router  # noqa: E402
from routers.videos import router as videos_router  # noqa: E402
from routers.dashboard import router as dashboard_router  # noqa: E402
from routers.live_sessions import router as live_sessions_router  # noqa: E402
from routers.exams import router as exams_router  # noqa: E402
from routers.assignments import router as assignments_router  # noqa: E402
from routers.progress import router as progress_router  # noqa: E402
from routers.certificates import router as certificates_router  # noqa: E402
from routers.learning_paths import router as learning_paths_router  # noqa: E402
from routers.reports import router as reports_router  # noqa: E402
from routers.course_rules import router as course_rules_router  # noqa: E402
from routers.trainers import router as trainers_router  # noqa: E402
from routers.feedback import router as feedback_router  # noqa: E402
from routers.discussions import router as discussions_router  # noqa: E402
from routers.notifications import router as notifications_router  # noqa: E402
from routers.demo_requests import router as demo_requests_router  # noqa: E402
from routers.activity import router as activity_router  # noqa: E402
from fastapi import Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

try:  # launched as `backend.server` (the default)
    from backend.clerk_auth import clerk_router
except ModuleNotFoundError:  # launched from inside backend/ as `server`
    from clerk_auth import clerk_router

api_router.include_router(courses_router)
api_router.include_router(identity_router)
api_router.include_router(orgs_router)
api_router.include_router(groups_router)
api_router.include_router(course_categories_router)
api_router.include_router(enrollments_router)
api_router.include_router(content_router)
api_router.include_router(files_router)
api_router.include_router(videos_router)
api_router.include_router(dashboard_router)
api_router.include_router(live_sessions_router)
api_router.include_router(exams_router)
api_router.include_router(assignments_router)
api_router.include_router(progress_router)
api_router.include_router(certificates_router)
api_router.include_router(learning_paths_router)
api_router.include_router(reports_router)
api_router.include_router(course_rules_router)
api_router.include_router(trainers_router)
api_router.include_router(feedback_router)
api_router.include_router(discussions_router)
api_router.include_router(notifications_router)
api_router.include_router(demo_requests_router)
api_router.include_router(activity_router)


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    # Consistent {detail} body (same shape as FastAPI's HTTPException); details go to the log only.
    logging.getLogger("api").exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong. Please try again."})


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.path.startswith("/api/") and not request.url.path.startswith("/api/__clerk"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


app.include_router(clerk_router)  # /api/clerk/config and /api/__clerk/*

# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)
