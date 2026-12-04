import os
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .extraction import extractor_mode
from .store import ROOT, Store
from .workflow import StaleProposal, approve, get_case, ingest


class NewCase(BaseModel):
    body: str = Field(max_length=24_000)
    source_id: str | None = Field(default=None, max_length=200)

    @field_validator('body')
    @classmethod
    def meaningful_text(cls, value):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError('Enter an email before analyzing it.')
        return cleaned


class Approval(BaseModel):
    revision: int = Field(ge=1)


def create_app(path=None):
    store = Store(path or os.getenv('TRANSFER_DESK_DB') or ROOT / 'var' / 'desk.sqlite3')

    @asynccontextmanager
    async def lifespan(_app):
        store.setup()
        yield

    app = FastAPI(title='Transfer Desk', lifespan=lifespan)
    app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')

    @app.get('/', include_in_schema=False)
    def index():
        return FileResponse(ROOT / 'static' / 'index.html')

    @app.get('/desk')
    def desk():
        with store.connect() as db:
            plan = dict(db.execute('SELECT * FROM plan').fetchone())
            orders = [dict(row) for row in db.execute('SELECT * FROM purchase_orders ORDER BY number, line')]
            warehouses = [dict(row) for row in db.execute('SELECT * FROM warehouses ORDER BY id')]
            transfers = [dict(row) for row in db.execute('SELECT * FROM transfers ORDER BY approved_at DESC, id DESC')]
        return {'plan': plan, 'orders': orders, 'warehouses': warehouses, 'transfers': transfers, 'mode': extractor_mode()}

    @app.post('/cases')
    def new_case(payload: NewCase):
        try:
            case_id = ingest(store, payload.body, payload.source_id or uuid4().hex)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return get_case(store, case_id)

    @app.get('/cases/{case_id}')
    def case_detail(case_id: str):
        try:
            return get_case(store, case_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post('/proposals/{proposal_id}/approve')
    def approve_proposal(proposal_id: str, payload: Approval):
        try:
            return approve(store, proposal_id, payload.revision)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StaleProposal as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app


app = create_app()
