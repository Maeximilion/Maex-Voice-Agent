"""The ops API of a stack: thin shells around the domain (#571, docs/23 §8).

Own token (`OPS_TOKEN`), held only by the operator dashboard, which reaches the
stack's api over the internal `ops` network; the proxy answers 404 for the path.

Every route needs the key of the customer the dashboard means (`_customer`,
#811): a stack that is not that customer's refuses before anything is read or
written. `/status` and `/figures` answer with counts, times and codes.
`/calls` and `/calls/<call_id>` (one call with its tool calls, for the dev
tools) answer with what guests did, so they need a reason and the operator's
account (`require_ops_reason`) and are in the audit log before they answer.

`/access` and the steps behind it (both PINs, devices, a setup link),
`/call-mode`, `/team-phone` and `/team-phone/standard` show a secret or change
the restaurant. Each needs the reason and the account too. Each answers with
the state after the step (`domain/operator.py` `access`), which holds no
secret; a shown PIN and a new setup link are the only secrets an answer
carries, once. The state carries its version, and a step that changes
something sends back the version of its page (`seen`): from a page the
restaurant changed since, it is refused with 412 (#811).
"""

import uuid
from dataclasses import asdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Header
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from api.core import envelope
from api.core import time as clock
from api.core.auth import require_menu_reason, require_ops_reason, require_ops_token
from api.core.errors import Conflict, NotFound
from api.core.ops_reason import NO_RESTAURANT, OpsReader
from api.db import get_db
from api.domain import operator
from api.domain.access.sessions import stack_tenant_id
from api.domain.calls.figures import Figures
from api.domain.calls.log import call_for_support, calls_for_support
from api.domain.menu import importer
from api.domain.status import overview
from api.models import Tenant
from api.schemas.ops import (
    CallMode,
    MenuImport,
    PinSet,
    PinShown,
    SetupLink,
    SignOut,
    TeamPhone,
)

router = APIRouter(prefix="/v1/ops", dependencies=[Depends(require_ops_token)])


def _tenant(session: Session) -> Tenant:
    tenant_id = stack_tenant_id(session)
    tenant = session.get(Tenant, tenant_id) if tenant_id else None
    if tenant is None:
        raise NotFound(NO_RESTAURANT)
    return tenant


def _names(tenant: Tenant) -> dict[str, Any]:
    """Every answer names its restaurant: the dashboard checks that the stack
    it asked is the one that answers."""
    return {"key": tenant.customer_key, "name": tenant.name}


def _customer(
    x_ops_customer: str = Header(default=""), session: Session = Depends(get_db)
) -> Tenant:
    """The stack's restaurant, when it is the customer the dashboard means.
    A restaurant without a key is nobody's: nothing ties it to that customer."""
    tenant = _tenant(session)
    if not tenant.customer_key or tenant.customer_key != x_ops_customer:
        raise Conflict("this stack is not that customer's", status=409)
    return tenant


def _figures(figures: Figures) -> dict[str, Any]:
    return asdict(figures) | {
        "accuracy_percent": figures.accuracy_percent,
        "cost_per_order_cents": figures.cost_per_order_cents,
        "handed_over_percent": figures.handed_over_percent,
    }


@router.get("/status")
def status(
    tenant: Tenant = Depends(_customer), session: Session = Depends(get_db)
) -> JSONResponse:
    found = overview.status(session, tenant, clock.utcnow())
    data = asdict(found) | {"today": _figures(found.today)}
    del data["tenant_key"], data["tenant_name"]
    return envelope.ok(jsonable_encoder({"tenant": _names(tenant), **data}))


@router.get("/figures")
def figures(
    tenant: Tenant = Depends(_customer), session: Session = Depends(get_db)
) -> JSONResponse:
    found = overview.week(session, tenant, clock.utcnow())
    return envelope.ok(
        jsonable_encoder(
            {
                "tenant": _names(tenant),
                "business_day": found.business_day,
                "week": _figures(found.week),
                "days": [{"day": day, **_figures(one)} for day, one in found.days],
            }
        )
    )


@router.get("/calls")
def calls(
    day: date,
    reader: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    """The calls of one business day, never a span: no bulk export over this
    API (docs/23 §8)."""
    names = _names(tenant)
    rows = calls_for_support(
        session,
        tenant,
        day,
        clock.utcnow(),
        actor=reader.actor,
        reason=reader.reason,
        reference=reader.reference,
    )
    return envelope.ok(
        jsonable_encoder(
            {"tenant": names, "business_day": day, "calls": [asdict(r) for r in rows]}
        )
    )


@router.get("/calls/{call_id}")
def call(
    call_id: uuid.UUID,
    reader: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    """One call and its tool calls (docs/23 §5 "Dev tools"). A call this
    restaurant does not have is `call: null` under the restaurant's name, not
    `not_found`: that code says the stack has no restaurant."""
    names = _names(tenant)
    found = call_for_support(
        session,
        tenant,
        call_id,
        clock.utcnow(),
        actor=reader.actor,
        reason=reader.reason,
        reference=reader.reference,
    )
    return envelope.ok(
        jsonable_encoder(
            {
                "tenant": names,
                "call_id": call_id,
                "call": asdict(found) if found else None,
            }
        )
    )


def _access(session: Session, tenant: Tenant, **shown: Any) -> JSONResponse:
    """The state after a step, and what the step alone shows."""
    found = operator.access(session, tenant, clock.utcnow())
    return envelope.ok(
        jsonable_encoder({"tenant": _names(tenant), **asdict(found), **shown})
    )


@router.get("/access")
def access(
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    found = operator.read_access(session, tenant, clock.utcnow(), by)
    return envelope.ok(jsonable_encoder({"tenant": _names(tenant), **asdict(found)}))


@router.post("/access/pin/show")
def pin_show(
    body: PinShown,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    """A post: the look is written down, and nothing may repeat or keep it."""
    pin = operator.show_pin(session, tenant, body.which, by)
    return _access(session, tenant, pin=pin)


@router.post("/access/pin")
def pin_set(
    body: PinSet,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    operator.set_pin(
        session, tenant, body.which, body.pin, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant)


@router.post("/access/sign-out")
def sign_out(
    body: SignOut,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    ended = operator.sign_out(
        session, tenant, body.device, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant, signed_out=ended)


@router.post("/access/setup-link")
def setup_link(
    body: SetupLink,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    link, expires_at = operator.setup_link(
        session, tenant, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant, link=link, link_expires_at=expires_at)


@router.post("/call-mode")
def call_mode(
    body: CallMode,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    operator.set_call_mode(
        session, tenant, body.mode, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant)


@router.post("/team-phone")
def team_phone(
    body: TeamPhone,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    operator.set_team_phone(
        session, tenant, body.number, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant)


@router.post("/team-phone/standard")
def team_phone_standard(
    body: TeamPhone,
    by: OpsReader = Depends(require_ops_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    operator.set_standard_team_phone(
        session, tenant, body.number, clock.utcnow(), by, seen=body.seen
    )
    return _access(session, tenant)


# Why an import stored nothing, for a cause the files' checks do not name.
TOO_MANY_GONE = "It would deactivate more than half of the active menu: nothing stored."
DATABASE_REFUSED = "The database refused a row: nothing stored."
OUTCOME_UNKNOWN = (
    "The commit did not finish, so it is unknown whether the import was stored."
    " Run a dry run with the same files: if it counts no change, it was."
)


@router.post("/menu/import")
def menu_import(
    body: MenuImport,
    by: OpsReader = Depends(require_menu_reason),
    tenant: Tenant = Depends(_customer),
    session: Session = Depends(get_db),
) -> JSONResponse:
    """The importer as `scripts/import_menu.py` runs it, under the operator's
    account and reason. The audit row is the importer's own `menu.imported`,
    written only when the import changed something. `unclear` marks the one
    problem after which the import may still have been stored."""
    plan = importer.parse({str(name): text for name, text in body.files.items()})
    report: importer.Report | None = None
    problem: str | None = None
    if plan.ok:
        try:
            report = importer.apply(
                session,
                tenant.id,
                plan,
                apply_price_changes=body.apply_price_changes,
                deactivate_missing=body.deactivate_missing,
                dry_run=body.dry_run,
                actor=by.actor,
                reason={"reason": by.reason, "reference": by.reference},
            )
        except importer.MassDeactivationError:
            problem = TOO_MANY_GONE
        except ValueError as exc:
            # The menu holds the same number twice (23A and 23a): a person decides.
            problem = str(exc)
        except importer.CommitOutcomeUnknownError:
            problem = OUTCOME_UNKNOWN
        except DBAPIError:
            session.rollback()
            problem = DATABASE_REFUSED
    return envelope.ok(
        jsonable_encoder(
            {
                "tenant": _names(tenant),
                "errors": plan.errors,
                "warnings": plan.warnings,
                "problem": problem,
                "unclear": problem == OUTCOME_UNKNOWN,
                "report": asdict(report) | {"changed": report.changed}
                if report
                else None,
            }
        )
    )
