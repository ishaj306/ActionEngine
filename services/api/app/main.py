"""HTTP surface.

Storage is in-process for now, which is a deliberate staging decision rather
than an oversight: the extraction and reasoning modules are the risky part of
this system, and they are worth getting right before a schema is frozen around
their output. The persistence boundary is `Store`, so swapping it for Postgres
touches this file only.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from app.api.auth import Principal, current_user, settings
from app.api.export import calendar_for, enquiry_for
from app.api.limits import requests as request_limit
from app.api.limits import uploads as upload_limit
from app.api.observability import configure_logging, spend
from app.api.schemas import (
    AnalysisOut,
    ComparisonOut,
    ErrorOut,
    PlanPatch,
    PortfolioOut,
    PortfolioRequest,
)
from app.comparison.changes import compare
from app.comparison.crossdoc import review
from app.modules.extraction.model import build_extractor
from app.modules.ingestion.document import ParsedDocument, UnsupportedDocument, parse
from app.modules.reasoning.relevance import Profile
from app.pipeline import Analysis, analyse
from app.store import DocumentStore, StoredDocument, build_store

logger = logging.getLogger("action_engine")

#: Refuse anything larger before reading it into memory.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

#: Longest stored filename. The SQL column is VARCHAR(512); Postgres rejects a
#: longer value outright, which would turn a long client-supplied name into a
#: 500 after the analysis had already run. 255 is what filesystems allow anyway.
MAX_FILENAME_CHARS = 255

#: Documents retained in process. Oldest are evicted; this is a demo cache, not
#: a database, and the eviction is what keeps memory bounded.
MAX_RETAINED_DOCUMENTS = 64

_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]


@dataclass(frozen=True, slots=True)
class Reading:
    """A stored document with its plan worked out.

    Not persisted. The plan is re-derived on every read -- about five
    milliseconds -- rather than cached in a column, because the analysis shape
    changes with every extraction improvement and a column holding last month's
    output is worse than no column: it looks current.
    """

    stored: StoredDocument
    analysis: AnalysisOut
    #: The same reading in domain form, for cross-document reasoning.
    reading: Analysis


store: DocumentStore = build_store()

#: Built once. None unless EXTRACTION_MODE asks for the model arm *and* a key
#: is present, so the default deployment costs nothing and behaves exactly as
#: it did before this existed.
extractor = build_extractor()

configure_logging(json_output=os.getenv("LOG_FORMAT", "json") == "json")

app = FastAPI(
    title="Document → Action Engine",
    version="0.1.0",
    summary="Turns notices into evidence-backed, dependency-ordered action plans.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.exception_handler(UnsupportedDocument)
async def _unsupported(_request, exc: UnsupportedDocument) -> JSONResponse:
    return JSONResponse(
        status_code=415,
        content=ErrorOut(
            detail=str(exc),
            remedy="Upload a PDF with a text layer, or a plain text file.",
        ).model_dump(),
    )


@app.get("/health")
def health() -> dict[str, str]:
    """Unauthenticated on purpose: a load balancer has no token.

    It reports liveness and whether auth is configured, and nothing about any
    document or user.
    """
    return {
        "status": "ok",
        "time": datetime.now(UTC).isoformat(),
        "auth": "configured" if settings.is_configured else (
            "development" if settings.dev_user else "unconfigured"
        ),
        "extraction": "hybrid" if extractor else "rules",
    }


@app.get("/v1/usage")
def usage(caller: Principal = Depends(current_user)) -> dict[str, float | int]:
    """Model spend for this process.

    Per-process and reset on restart -- a signal, not an accounting system.
    Watch `cache_hit_rate`: the system prompt and schema are identical on every
    request, so a rate stuck near zero means something volatile has leaked into
    the cached prefix and every call is paying full price for it.
    """
    request_limit.check(caller.user_id)
    return spend.snapshot()


@app.post("/v1/documents", response_model=AnalysisOut, status_code=201)
async def upload(
    file: UploadFile = File(...),
    caller: Principal = Depends(current_user),
) -> AnalysisOut:
    """Parse and analyse an uploaded document.

    Synchronous because rule-based analysis of a notice completes in
    milliseconds. Once a model is in the pipeline this becomes a job returning
    202, and the response model already carries everything the polling client
    would need.
    """
    upload_limit.check(caller.user_id)

    payload = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
        )
    if not payload:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    document = parse(payload, filename=file.filename)
    result = _record(
        document,
        filename=_clean_filename(file.filename, default="untitled"),
        owner_id=caller.user_id,
    ).analysis

    # Filename and counts only. A log line is the easiest place for document
    # content to end up somewhere it was never meant to go.
    logger.info(
        "analysed %s for %s: %d actions, %d gaps, %.1fms",
        result.filename,
        caller.user_id,
        len(result.actions),
        len(result.gaps),
        result.duration_ms,
    )
    return result


@app.post("/v1/documents/text", response_model=AnalysisOut, status_code=201)
def upload_text(
    body: dict[str, str],
    caller: Principal = Depends(current_user),
) -> AnalysisOut:
    """Analyse pasted text.

    The fastest path to a first result, and the one the sample documents use --
    a new user should see what the engine does before deciding whether to hand
    it a real document.
    """
    from app.modules.ingestion.document import from_text

    upload_limit.check(caller.user_id)

    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="No text was provided.")
    if len(text) > 200_000:
        raise HTTPException(status_code=413, detail="Text exceeds 200,000 characters.")

    document = from_text(text)
    return _record(
        document,
        filename=_clean_filename(body.get("filename"), default="Pasted text"),
        owner_id=caller.user_id,
    ).analysis


def _clean_filename(name: str | None, *, default: str) -> str:
    """A client-supplied filename made safe to store and display.

    Control characters are dropped (a newline in a name would forge a log
    line) and the length is capped to fit the column.
    """
    cleaned = "".join(
        character for character in (name or "") if character.isprintable()
    ).strip()
    return cleaned[:MAX_FILENAME_CHARS].rstrip() or default


def _record(
    document: ParsedDocument,
    *,
    filename: str,
    owner_id: str,
    document_id: str | None = None,
    completed: frozenset[str] = frozenset(),
    profile: Profile | None = None,
) -> Reading:
    """Store a document under some working state, and return its plan."""
    stored = StoredDocument(
        # A random id, not a hash of the content. A content hash is identical
        # for everyone who uploads the same circular, which turns a document id
        # into a guess anyone can make about somebody else's upload.
        id=document_id or uuid4().hex,
        owner_id=owner_id,
        filename=filename,
        content_hash=sha256(document.text.encode()).hexdigest(),
        document=document,
        completed=completed,
        profile=profile,
    )
    store.put(stored)
    return _read(stored)


def _read(stored: StoredDocument) -> Reading:
    """Derive the plan for a stored document."""
    analysis = analyse(
        stored.document,
        today=date.today(),
        document_id=stored.id,
        completed=stored.completed,
        profile=stored.profile,
        extractor=extractor,
    )
    return Reading(
        stored=stored,
        analysis=AnalysisOut.of(
            analysis, filename=stored.filename, text=stored.document.text
        ),
        reading=analysis,
    )


@app.get("/v1/documents", response_model=list[AnalysisOut])
def list_documents(caller: Principal = Depends(current_user)) -> list[AnalysisOut]:
    """The caller's recent documents, most recent first.

    Bounded, because each one's plan is re-derived rather than read from a
    cache. Twenty is generous for a listing and keeps the request in the tens
    of milliseconds.
    """
    request_limit.check(caller.user_id)
    return [_read(stored).analysis for stored in store.recent(owner_id=caller.user_id)]


@app.get("/v1/documents/{document_id}", response_model=AnalysisOut)
def get_document(
    document_id: str,
    caller: Principal = Depends(current_user),
) -> AnalysisOut:
    return _require(document_id, caller).analysis


@app.patch("/v1/documents/{document_id}", response_model=AnalysisOut)
def update_plan(
    document_id: str,
    patch: PlanPatch,
    caller: Principal = Depends(current_user),
) -> AnalysisOut:
    """Update the reader's working state and re-derive the plan from it.

    Ticking a step off is not a display concern. A completed prerequisite stops
    blocking what depends on it and stops counting against feasibility, so the
    honest response to a tick is a recomputed plan rather than a struck-through
    line. Re-analysis runs against the stored parsed document, so page maps and
    OCR confidence are exactly what they were on upload.
    """
    record = _require(document_id, caller)

    completed = record.stored.completed
    if patch.completed is not None:
        known = {action.id for action in record.analysis.actions}
        unknown = sorted(set(patch.completed) - known)
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"No such action(s) in this plan: {', '.join(unknown)}.",
            )
        completed = frozenset(patch.completed)

    profile = record.stored.profile
    if patch.clear_profile:
        profile = None
    elif patch.profile is not None:
        profile = patch.profile.to_domain()

    return _record(
        record.stored.document,
        filename=record.stored.filename,
        owner_id=caller.user_id,
        document_id=document_id,
        completed=completed,
        profile=profile,
    ).analysis


@app.get("/v1/documents/{document_id}/calendar.ics", response_class=PlainTextResponse)
def calendar(
    document_id: str,
    caller: Principal = Depends(current_user),
) -> PlainTextResponse:
    """The dated steps as an iCalendar file.

    Served as a download rather than pushed to a calendar account. A live
    integration would need OAuth scopes, a token store and a consent screen to
    deliver what a file delivers, and would put writes into somebody's calendar
    on the strength of an extraction.
    """
    record = _require(document_id, caller)
    return PlainTextResponse(
        content=calendar_for(record.analysis),
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{_ascii_slug(record.stored.filename)}.ics"'
            )
        },
    )


class EnquiryOut(BaseModel):
    subject: str
    body: str
    question_count: int


@app.get("/v1/documents/{document_id}/enquiry", response_model=EnquiryOut)
def enquiry(
    document_id: str,
    caller: Principal = Depends(current_user),
) -> EnquiryOut:
    """A draft email asking whatever the document failed to state."""
    draft = enquiry_for(_require(document_id, caller).analysis)
    return EnquiryOut(
        subject=draft.subject,
        body=draft.body,
        question_count=draft.question_count,
    )


@app.get("/v1/documents/{document_id}/changes", response_model=ComparisonOut)
def changes(
    document_id: str,
    since: str,
    caller: Principal = Depends(current_user),
) -> ComparisonOut:
    """What changed between an earlier reading of a document and this one.

    Compares findings, not text. A reissued notice is reflowed and renumbered,
    so a textual diff of two versions is almost all noise and the one line that
    matters -- the deadline moving forward four days -- is lost in it.
    """
    if since == document_id:
        raise HTTPException(
            status_code=422, detail="A document cannot be compared with itself."
        )
    previous = _require(since, caller)
    current = _require(document_id, caller)

    return ComparisonOut.of(
        compare(previous.reading, current.reading),
        previous_document_id=since,
        current_document_id=document_id,
    )


@app.post("/v1/portfolio", response_model=PortfolioOut)
def portfolio(
    request: PortfolioRequest,
    caller: Principal = Depends(current_user),
) -> PortfolioOut:
    """Read several analysed documents as one body of instructions.

    Contradictions between them are the output worth having: a corrigendum that
    moves a date is only useful next to the notice it corrects.
    """
    seen: dict[str, tuple[str, Analysis]] = {}
    for document_id in request.document_ids:
        if document_id in seen:
            continue
        record = _require(document_id, caller)
        seen[document_id] = (record.stored.filename, record.reading)

    if len(seen) < 2:
        raise HTTPException(
            status_code=422,
            detail="At least two distinct documents are needed to compare them.",
        )
    return PortfolioOut.of(review(seen))


def _require(document_id: str, caller: Principal) -> Reading:
    """The caller's document, or 404.

    Someone else's document is a 404 rather than a 403, because a 403 confirms
    the id exists and that is precisely what a probe is looking for.
    """
    request_limit.check(caller.user_id)
    found = store.get(document_id, owner_id=caller.user_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such document.")
    return _read(found)


def _ascii_slug(filename: str) -> str:
    """A filename safe to put in a Content-Disposition header.

    Header values are latin-1; a document named in Devanagari would otherwise
    raise on the way out rather than simply download under a duller name.
    """
    stem = filename.rsplit(".", 1)[0][:60]
    cleaned = "".join(
        character if character.isalnum() or character in "-_ " else "-"
        for character in stem
        if character.isascii()
    ).strip()
    return cleaned or "plan"


@app.delete("/v1/documents/{document_id}", status_code=204)
def delete_document(
    document_id: str,
    caller: Principal = Depends(current_user),
) -> None:
    request_limit.check(caller.user_id)
    if not store.delete(document_id, owner_id=caller.user_id):
        raise HTTPException(status_code=404, detail="No such document.")


class DeletionOut(BaseModel):
    deleted: int


@app.delete("/v1/documents", response_model=DeletionOut)
def delete_everything(caller: Principal = Depends(current_user)) -> DeletionOut:
    """Remove everything this user uploaded.

    People hand this system marksheets and identity documents. Being able to
    take all of it back in one action, without contacting anybody, is part of
    what makes handing it over reasonable in the first place.
    """
    request_limit.check(caller.user_id)
    removed = store.delete_all(owner_id=caller.user_id)
    logger.info("deleted %d documents for %s", removed, caller.user_id)
    return DeletionOut(deleted=removed)
