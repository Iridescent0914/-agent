"""Canonical authentication endpoints sharing the existing account/session rules."""

from fastapi import APIRouter

from app.api.routes.teaching_auth import activity, login, logout, me, register, registration_policy


router = APIRouter(prefix="/auth", tags=["auth"])
router.add_api_route("/me", me, methods=["GET"])
router.add_api_route("/login", login, methods=["POST"])
router.add_api_route("/register", register, methods=["POST"], status_code=201)
router.add_api_route("/registration-policy", registration_policy, methods=["GET"])
router.add_api_route("/activity", activity, methods=["POST"])
router.add_api_route("/logout", logout, methods=["POST"], status_code=204)
