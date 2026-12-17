"""Only unresolved automatic recognition may reopen a submitted answer page."""
from sqlalchemy import select

from app.models import AnswerCardArtifact, AnswerPageCollection, AnswerTranscription, Attempt


def repairable_page_nos(db, paper_id, artifact_id):
    head = db.scalar(select(AnswerTranscription).join(AnswerPageCollection,
        AnswerPageCollection.id == AnswerTranscription.collection_id).join(AnswerCardArtifact,
        AnswerCardArtifact.id == AnswerPageCollection.artifact_id).where(
        AnswerCardArtifact.paper_instance_id == paper_id, AnswerCardArtifact.id == artifact_id,
        AnswerTranscription.submission_id.is_not(None)))
    if head is None:
        return set()
    return {unit["page_no"] for attempt in db.scalars(select(Attempt).where(
        Attempt.submission_id == head.submission_id, Attempt.grade_status == "needs_review",
        Attempt.manual_override.is_(False)))
        if attempt.grading_details.get("recognition_accepted_automatically") is True
        for unit in attempt.grading_details.get("recognition_issues", [])
        if type(unit.get("page_no")) is int}
