import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import llm
from .chat import read_thread, run_chat
from .operations import (STALE_PROMOTION, ActionConflict, add_mail, approve_action, mailbox, outbox,
                         prepare_promotion_transfer, read_desk, read_inventory)
from .ops import export_feedback_jsonl, record_feedback, telemetry_summary
from .store import ROOT, Store
from .workflow import StaleProposal, approve, get_case, ingest


SECURITY_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy': (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
}


class NewCase(BaseModel):
    model_config = ConfigDict(extra='forbid')

    body: str = Field(max_length=24_000)
    source_id: str | None = Field(default=None, max_length=200, pattern=r'^[^\r\n\x00-\x1f]+$')

    @field_validator('body')
    @classmethod
    def meaningful_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError('Enter an email before analyzing it.')
        return cleaned


class Approval(BaseModel):
    model_config = ConfigDict(extra='forbid')

    revision: int = Field(ge=1)


class ChatTurn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    turn_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    message: str = Field(min_length=1, max_length=4000)
    view_sku: str | None = Field(default=None, pattern=r'^[A-Z0-9-]{1,30}$')


class InboxEmail(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    sender: str = Field(min_length=3, max_length=254, pattern=r'^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$')
    subject: str = Field(min_length=1, max_length=140, pattern=r'^[^\r\n]+$')
    body: str = Field(min_length=1, max_length=12000)


class FeedbackIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    ref_type: Literal['case', 'turn', 'scenario', 'action']
    ref_id: str = Field(min_length=1, max_length=64, pattern=r'^[^\r\n\x00-\x1f]+$')
    verdict: Literal['good', 'wrong_po', 'wrong_date', 'bad_transfer', 'hallucination', 'other']
    reason: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)


HexId = Annotated[str, Path(pattern=r'^[a-f0-9]{32}$')]


def create_app(path=None):
    if path is None:
        llm.load_dotenv(ROOT / '.env')
    store = Store(path or os.getenv('TRANSFER_DESK_DB') or ROOT / 'var' / 'desk.sqlite3')

    @asynccontextmanager
    async def lifespan(_app):
        store.setup()
        try:
            yield
        finally:
            llm.close_client()

    app = FastAPI(title='Supply OS', lifespan=lifespan)

    @app.middleware('http')
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response

    app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')

    @app.get('/', include_in_schema=False)
    def index(case: str | None = Query(default=None, max_length=64)):
        return FileResponse(ROOT / 'static' / ('index.html' if case else 'workspace.html'))

    @app.get('/review', include_in_schema=False)
    def review():
        return FileResponse(ROOT / 'static' / 'index.html')

    @app.get('/ops', include_in_schema=False)
    def ops_dashboard():
        return FileResponse(ROOT / 'static' / 'ops.html')

    @app.get('/ops/telemetry')
    def ops_telemetry():
        return telemetry_summary(store)

    @app.post('/ops/feedback')
    def ops_feedback(payload: FeedbackIn):
        return record_feedback(store, ref_type=payload.ref_type, ref_id=payload.ref_id,
                               verdict=payload.verdict, reason=payload.reason, notes=payload.notes)

    @app.get('/ops/feedback.jsonl', include_in_schema=False)
    def ops_feedback_export():
        return PlainTextResponse(export_feedback_jsonl(store), media_type='application/x-ndjson')

    @app.get('/inventory')
    def inventory(sku: str | None = Query(default=None, max_length=40)):
        try:
            return {**read_inventory(store, sku, projections=True), 'mode': llm.model_for()}
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get('/mailbox')
    def get_mailbox():
        return {'inbox': mailbox(store), 'outbox': outbox(store)}

    @app.post('/mailbox')
    def import_email(payload: InboxEmail):
        return add_mail(store, payload.sender, payload.subject, payload.body)

    @app.get('/chat/{thread_id}')
    def chat_history(thread_id: HexId):
        return read_thread(store, thread_id)

    @app.get('/chat/{thread_id}/activity')
    def chat_activity(thread_id: HexId):
        state = read_thread(store, thread_id, with_activity=True)
        return {'turns': [{'id': turn['id'], 'activity': turn['activity']} for turn in state['turns']]}

    @app.post('/chat/{thread_id}/turns')
    def chat_turn(thread_id: HexId, payload: ChatTurn):
        try:
            return run_chat(store, thread_id, payload.turn_id, payload.message, view_sku=payload.view_sku)
        except ActionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post('/chat/{thread_id}/actions/{action_id}/approve')
    def confirm_action(thread_id: HexId, action_id: HexId):
        try:
            result = approve_action(store, thread_id, action_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ActionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result['status'] == 'stale':
            raise HTTPException(status_code=409, detail=STALE_PROMOTION)
        return result

    @app.post('/chat/{thread_id}/scenarios/{scenario_id}/draft')
    def draft_scenario(thread_id: HexId, scenario_id: HexId):
        try:
            return prepare_promotion_transfer(store, thread_id, scenario_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ActionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get('/desk')
    def desk():
        return {**read_desk(store), 'mode': llm.model_for()}

    @app.post('/cases')
    def new_case(payload: NewCase):
        try:
            case_id = ingest(store, payload.body, payload.source_id or uuid4().hex)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return get_case(store, case_id)

    @app.get('/cases/{case_id}')
    def case_detail(case_id: HexId):
        try:
            return get_case(store, case_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post('/proposals/{proposal_id}/approve')
    def approve_proposal(proposal_id: HexId, payload: Approval):
        try:
            return approve(store, proposal_id, payload.revision)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StaleProposal as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
