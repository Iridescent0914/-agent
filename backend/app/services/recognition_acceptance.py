"""Distinguish teacher review from explicit, audited automatic grading."""


def recognition_accepted(details):
    details = details or {}
    provenance = details.get("answer_transcription") or {}
    return details.get("recognition_reviewed") is True or (
        details.get("recognition_accepted_automatically") is True
        and provenance.get("kind") == "stage6_auto_grading"
        and bool(provenance.get("grading_run_id"))
    )
