from fastapi import APIRouter, Depends
from app.api.routes import auth, teaching_auth
from app.api.routes import admin_invitations, admin_overview, admin_accounts
from app.services.teaching_access import authorize
from app.api.routes import assessment
from app.api.routes import answer_uploads
from app.api.routes import assignment_grading
from app.api.routes import assignment_exports

from app.api.routes import analytics, assignments, classes, exam_points, health, import_auth, papers, profile, question_imports, questions, recognition, students, submissions


api_router = APIRouter()
teaching_dependencies = [Depends(authorize)]
api_router.include_router(auth.router)
api_router.include_router(admin_invitations.router)
api_router.include_router(admin_overview.router)
api_router.include_router(admin_accounts.router)
api_router.include_router(teaching_auth.router)
api_router.include_router(assessment.router, dependencies=teaching_dependencies)
api_router.include_router(answer_uploads.router, dependencies=teaching_dependencies)
api_router.include_router(assignment_grading.router, dependencies=teaching_dependencies)
api_router.include_router(health.router)
api_router.include_router(questions.router)
api_router.include_router(exam_points.router)
api_router.include_router(import_auth.router)
api_router.include_router(question_imports.router)
api_router.include_router(students.router, dependencies=teaching_dependencies)
api_router.include_router(classes.router, dependencies=teaching_dependencies)
api_router.include_router(profile.router, dependencies=teaching_dependencies)
api_router.include_router(assignments.router, dependencies=teaching_dependencies)
api_router.include_router(assignment_exports.router, dependencies=teaching_dependencies)
api_router.include_router(papers.router, dependencies=teaching_dependencies)
api_router.include_router(submissions.router, dependencies=teaching_dependencies)
api_router.include_router(analytics.router, dependencies=teaching_dependencies)
api_router.include_router(recognition.router, dependencies=teaching_dependencies)
