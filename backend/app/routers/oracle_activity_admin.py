"""Authenticated, audited operational controls for the derived Model B route."""
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.core.config import settings
from app.db.session import get_db
from app.core.admin_security import require_admin_principal
from app.models.action import Action
from app.models.factory import Factory
from app.models.oracle_activity import OracleActivityAdminConfig, OracleActivityAudit, OracleActivityEligibility, OracleActivityLegacyDisposition, OracleActivityMessage, OracleActivitySettings, OracleActivitySource, OracleActivityState
from app.models.oracle_catalogue import OraclePayrollTimeType
from app.models.oracle_catalogue import OracleCell, OracleMachine, OracleWorkArea
from app.models.perimeter import FactoryPerimeterEvent
from app.models.person_badge_assignment import PersonBadgeAssignment
from app.models.terminal import Terminal
from app.models.time_event import TimeEvent
from app.services.oracle_activity_outbox import disable_activity_transmission
from app.services.oracle_activity_planner import Activity, ContractError

router = APIRouter(prefix="/api/v1/admin/oracle-activity", tags=["oracle-activity-admin"])
POC_CELL_TERMINAL_CODES = ("T0007", "T0008", "T0010", "T0014")
LEGACY_CUTOFF = datetime(2026, 11, 6, 13, tzinfo=timezone.utc)
OPERATIONAL_COHORT_START = datetime(2026, 12, 1, tzinfo=timezone.utc)

def admin_actor(request: Request) -> str:
    return require_admin_principal(request, getattr(request.app.state, "admin_authentication_provider", None))

def _audit(db: Session, actor: str, action: str, detail: dict) -> None:
    db.add(OracleActivityAudit(action=action, actor=actor, at=datetime.now(timezone.utc), detail=detail))

class MappingUpdate(BaseModel):
    mapping_revision: str = Field(min_length=1, max_length=80)
    review_reference: str = Field(min_length=1, max_length=200)
    company_time_reviewed: bool = False
    company_payroll_type: str = "Company Time ES"
    workstation_actions: dict[str, dict]

class EligibilityUpdate(BaseModel):
    factory_code: str = Field(min_length=1, max_length=64)
    badge: str = Field(min_length=1, max_length=80)
    eligible: bool
    review_reference: str = Field(min_length=1, max_length=200)

class StreamActivation(BaseModel):
    mapping_revision: str = Field(min_length=1, max_length=80)
    review_reference: str = Field(min_length=1, max_length=200)
    cutover_after: datetime
    company: bool = False
    workstation: bool = False
    company_inside: bool = False
    workstation_inside: bool = False
    activity: dict | None = None

class HoldUpdate(BaseModel):
    domain: Literal["COMPANY", "WORKSTATION"]
    reason: str = Field(min_length=1, max_length=500)
    review_reference: str = Field(min_length=1, max_length=200)

class HoldResolution(BaseModel):
    domain: Literal["COMPANY", "WORKSTATION"]
    opening_inside: bool
    review_reference: str = Field(min_length=1, max_length=200)
    activity: dict | None = None
    boundary_at: datetime

class LegacyDisposition(BaseModel):
    # One explicitly reviewed event per request. This keeps the actor's
    # decision auditable and prevents broad or inferred cohort selection.
    event_id: str = Field(min_length=1, max_length=36)
    disposition: Literal["EXCLUDED_TEST", "QUARANTINED_HISTORICAL", "RECONCILIATION_HOLD"]
    reason: str = Field(min_length=8, max_length=500)
    review_reference: str = Field(min_length=1, max_length=200)

class LegacyDispositionResolution(BaseModel):
    resolution: Literal["KEEP_QUARANTINED", "RELEASE_TO_LEGACY_QUEUE"]
    reason: str = Field(min_length=8, max_length=500)
    review_reference: str = Field(min_length=1, max_length=200)
    replay_approval_reference: str | None = Field(default=None, min_length=1, max_length=200)

class TransmissionUpdate(BaseModel):
    domain: Literal["COMPANY", "WORKSTATION"]
    enabled: bool
    review_reference: str = Field(min_length=1, max_length=200)

@router.get("/status")
def status(actor: str = Depends(admin_actor), db: Session = Depends(get_db)):
    config, runtime = db.get(OracleActivityAdminConfig, 1), db.get(OracleActivitySettings, 1)
    counts = {name: db.scalar(select(func.count()).select_from(OracleActivityMessage).where(OracleActivityMessage.delivery_status == name)) or 0 for name in ("PENDING", "RETRY", "SENDING", "UNKNOWN", "SENT", "REJECTED")}
    return {"mapping_revision": runtime.mapping_revision if runtime and runtime.mapping_revision else (config.mapping_revision if config else None), "review_reference": config.review_reference if config else None,
        "automatic_scope": {"factory": settings.oracle_activity_automatic_factory,
            "terminals": settings.oracle_activity_automatic_terminals,
            "company": settings.oracle_activity_automatic_company,
            "cutover": settings.oracle_activity_automatic_cutover},
        "company_time_reviewed": bool(config and config.company_time_reviewed), "cutover_after": runtime.cutover_after if runtime else None,
        "streams": db.scalar(select(func.count()).select_from(OracleActivityState)) or 0,
        "sources": db.scalar(select(func.count()).select_from(OracleActivitySource)) or 0, "messages": counts,
        "workstation_transmission_enabled": bool(runtime and runtime.workstation_transmission_enabled),
        "company_transmission_enabled": bool(runtime and runtime.perimeter_transmission_enabled),
        "legacy_dispositions": db.scalar(select(func.count()).select_from(OracleActivityLegacyDisposition)) or 0,
        "process_gates": {"activity": settings.oracle_activity_enabled, "transmission": settings.oracle_activity_transmission_enabled, "company": settings.oracle_activity_factory_perimeter_enabled}}

@router.get("/candidates")
def candidates(factory_code: str = Query("ARGANDA", max_length=64), actor: str = Depends(admin_actor), db: Session = Depends(get_db)):
    terminals = db.scalars(select(Terminal).where(Terminal.factory_code == factory_code, Terminal.terminal_role == "CELL", Terminal.active.is_(True), Terminal.code.in_(POC_CELL_TERMINAL_CODES))).all()
    codes = [row.code for row in terminals]
    rows = db.execute(select(TimeEvent.person_id, func.count(TimeEvent.id), func.min(TimeEvent.event_datetime), func.max(TimeEvent.event_datetime)).where(TimeEvent.person_id.is_not(None), TimeEvent.terminal_code.in_(codes or ["__none__"]), TimeEvent.created_at >= OPERATIONAL_COHORT_START, TimeEvent.delivery_contract == "LEGACY").group_by(TimeEvent.person_id).order_by(TimeEvent.person_id)).all()
    identities = db.scalars(select(PersonBadgeAssignment).where(PersonBadgeAssignment.factory_code == factory_code, PersonBadgeAssignment.observed_to.is_(None)).order_by(PersonBadgeAssignment.person_id, PersonBadgeAssignment.id)).all()
    identity_map = {}
    for identity in identities:
        identity_map.setdefault(identity.person_id, []).append(identity)
    approved = {r.badge: r.eligible for r in db.scalars(select(OracleActivityEligibility).where(OracleActivityEligibility.factory_code == factory_code)).all()}
    return [{"factory_code": factory_code, "canonical_badge": b, "workstation_events": n,
        "first_event_at": first, "last_event_at": last,
        "identity_assignments": [{"source_person_id": i.source_person_id, "person_id": i.person_id,
            "credential_id": i.credential_id, "reader_id": i.reader_id, "source_system": i.source_system}
            for i in identity_map.get(b, [])],
        "canonical_identity_unique": len(identity_map.get(b, [])) == 1,
        "badge_snapshot_mismatches": db.scalar(select(func.count(TimeEvent.id)).where(
            TimeEvent.person_id == b, TimeEvent.terminal_code.in_(codes or ["__none__"]),
            ((TimeEvent.oracle_reporter_id.is_(None)) | (TimeEvent.oracle_reporter_id != b)
             | (TimeEvent.oracle_reporter_id_type != "BADGE")))) or 0,
        "approved_eligible": approved.get(b)} for b,n,first,last in rows]

@router.get("/reconciliation/open-workstations")
def open_workstations(factory_code:str=Query("ARGANDA",max_length=64),limit:int=Query(500,ge=1,le=2000),actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    """Read-only candidates where a real factory exit follows the last cell event."""
    terminals=db.scalars(select(Terminal).where(Terminal.factory_code==factory_code,Terminal.terminal_role=="CELL")).all()
    terminal_ids=[row.id for row in terminals]
    cell_rows=db.scalars(select(TimeEvent).where(TimeEvent.terminal_id.in_(terminal_ids or [-1]),TimeEvent.person_id.is_not(None),TimeEvent.state_effect.in_(("ENTER","EXIT"))).order_by(TimeEvent.event_datetime.desc(),TimeEvent.created_at.desc(),TimeEvent.id.desc())).all()
    perimeter_rows=db.scalars(select(FactoryPerimeterEvent).where(FactoryPerimeterEvent.factory_code==factory_code,FactoryPerimeterEvent.person_id.is_not(None)).order_by(func.coalesce(FactoryPerimeterEvent.effective_event_datetime,FactoryPerimeterEvent.event_datetime).desc())).all()
    latest_cell={}
    for row in cell_rows:
        latest_cell.setdefault(row.person_id,row)
    latest_company={}
    for row in perimeter_rows:
        latest_company.setdefault(row.person_id,row)
    result=[]
    for badge,cell in latest_cell.items():
        company=latest_company.get(badge)
        if cell.state_effect!="ENTER" or not company or company.direction!="EXIT": continue
        cell_at=cell.event_datetime; company_at=company.effective_event_datetime or company.event_datetime
        if company_at<=cell_at: continue
        result.append({"factory_code":factory_code,"badge":badge,"last_cell_event_id":cell.id,"last_cell_action":cell.action_code,"last_cell_at":cell_at,"last_cell_terminal":cell.terminal_code,"factory_exit_event_id":company.id,"factory_exit_at":company_at,"source_system":company.source_system,"source_transaction_id":company.source_transaction_id,"company_boundary":"OUTSIDE","workstation_boundary":"INSIDE","disposition":"Needs reviewed Workstation OUT reconciliation; no request generated"})
        if len(result)>=limit: break
    return result

@router.put("/mapping")
def put_mapping(payload: MappingUpdate, actor: str = Depends(admin_actor), db: Session = Depends(get_db)):
    if db.scalar(select(OracleActivityState.id).where(OracleActivityState.active_contract == "DERIVED").limit(1)):
        raise HTTPException(409, "Reviewed mapping is frozen while derived streams are active")
    if payload.company_time_reviewed:
        payroll = db.get(OraclePayrollTimeType, payload.company_payroll_type)
        if not payroll or not payroll.active: raise HTTPException(422, "Company PayrollTimeType must be active in the HR-Path catalogue")
    normalized = {}
    for code,item in payload.workstation_actions.items():
        action = db.scalar(select(Action).where(Action.code == code, Action.active.is_(True)))
        if not action: raise HTTPException(422, f"Unknown or inactive action: {code}")
        mode, payroll_code = item.get("mode"), item.get("payroll_time_type")
        if (action.state_effect == "ENTER" and mode != "ENTER") or (action.state_effect == "EXIT" and mode not in {"TRANSITION","END"}): raise HTTPException(422, f"Action {code} classification conflicts with direction")
        if mode not in {"ENTER", "TRANSITION", "END"}:
            raise HTTPException(422, f"Action {code} requires explicit ENTER, TRANSITION, or END classification")
        if mode != "END":
            payroll = db.get(OraclePayrollTimeType, payroll_code) if payroll_code else None
            if not payroll or not payroll.active: raise HTTPException(422, f"Action {code} requires active PayrollTimeType")
        action.oracle_activity_mode = mode
        if payroll_code is not None: action.oracle_payroll_time_type = payroll_code
        normalized[code] = {"mode":mode,"payroll_time_type":payroll_code}
    row = db.get(OracleActivityAdminConfig,1)
    if row is None: row=OracleActivityAdminConfig(id=1,mapping_revision=payload.mapping_revision,mapping_json={},company_time_reviewed=False,review_reference=payload.review_reference,updated_at=datetime.now(timezone.utc),updated_by=actor); db.add(row)
    row.mapping_revision,row.mapping_json=payload.mapping_revision,{"company_payroll_type":payload.company_payroll_type,"workstation_actions":normalized}
    row.company_time_reviewed,row.review_reference,row.updated_at,row.updated_by=payload.company_time_reviewed,payload.review_reference,datetime.now(timezone.utc),actor
    _audit(db,actor,"MAPPING_REVIEWED",{"mapping_revision":row.mapping_revision,"review_reference":row.review_reference,"company_time_reviewed":row.company_time_reviewed,"workstation_actions":normalized}); db.commit()
    return {"saved":True,"mapping_revision":row.mapping_revision,"actions":normalized}

@router.put("/eligibility")
def put_eligibility(payload: EligibilityUpdate, actor: str = Depends(admin_actor), db: Session = Depends(get_db)):
    if db.scalar(select(Factory.code).where(Factory.code==payload.factory_code,Factory.active.is_(True))) is None: raise HTTPException(422,"Factory is missing or inactive")
    identities=db.scalars(select(PersonBadgeAssignment).where(PersonBadgeAssignment.factory_code==payload.factory_code,PersonBadgeAssignment.person_id==payload.badge,PersonBadgeAssignment.observed_to.is_(None))).all()
    if len(identities)!=1: raise HTTPException(422,"Badge must resolve to exactly one current canonical SECURITY_DB assignment")
    row=db.scalar(select(OracleActivityEligibility).where(OracleActivityEligibility.factory_code==payload.factory_code,OracleActivityEligibility.badge==payload.badge))
    if row is None: row=OracleActivityEligibility(factory_code=payload.factory_code,badge=payload.badge,eligible=payload.eligible,review_reference=payload.review_reference,updated_at=datetime.now(timezone.utc),updated_by=actor); db.add(row)
    row.eligible,row.review_reference,row.updated_at,row.updated_by=payload.eligible,payload.review_reference,datetime.now(timezone.utc),actor
    _audit(db,actor,"EMPLOYEE_ELIGIBILITY_REVIEWED",payload.model_dump()); db.commit()
    return {"saved":True,"factory_code":row.factory_code,"badge":row.badge,"eligible":row.eligible}

@router.post("/streams/{factory_code}/{badge}/activate")
def activate(factory_code: str,badge: str,payload: StreamActivation,actor: str=Depends(admin_actor),db: Session=Depends(get_db)):
    if payload.cutover_after.tzinfo is None or payload.cutover_after.utcoffset() is None: raise HTTPException(422,"Cutover must include timezone offset")
    if not payload.company and not payload.workstation: raise HTTPException(422,"Select at least one domain")
    config=db.get(OracleActivityAdminConfig,1); eligible=db.scalar(select(OracleActivityEligibility).where(OracleActivityEligibility.factory_code==factory_code,OracleActivityEligibility.badge==badge,OracleActivityEligibility.eligible.is_(True)))
    if not config or config.mapping_revision!=payload.mapping_revision or not eligible: raise HTTPException(409,"Reviewed mapping and employee eligibility required")
    if payload.workstation and not (config.mapping_json or {}).get("workstation_actions"):
        raise HTTPException(409,"Reviewed Workstation action mappings are required")
    existing_derived_stream = db.scalar(select(OracleActivityState.id).where(OracleActivityState.active_contract == "DERIVED").limit(1)) is not None
    stream=db.scalar(select(OracleActivityState).where(OracleActivityState.factory_code==factory_code,OracleActivityState.badge==badge).with_for_update())
    if stream and stream.active_contract=="DERIVED" and stream.cutover_after!=payload.cutover_after: raise HTTPException(409,"Domains on a stream must share immutable cutover")
    resolved_dispositions=select(OracleActivityLegacyDisposition.event_id).where(OracleActivityLegacyDisposition.disposition.in_(("EXCLUDED_TEST","QUARANTINED_HISTORICAL")))
    unresolved=db.scalar(select(TimeEvent.id).where(TimeEvent.person_id==badge,TimeEvent.delivery_contract=="LEGACY",TimeEvent.delivery_status.in_(["PENDING","RETRY","SENDING","UNKNOWN"]),~TimeEvent.id.in_(resolved_dispositions)).limit(1))
    if unresolved: raise HTTPException(409,"Legacy records require audited disposition before activation")
    if stream is None: stream=OracleActivityState(factory_code=factory_code,badge=badge,state_json={},cutover_after=payload.cutover_after,next_sequence=1,next_source_sequence=1,active_contract="DERIVED",workstation_active=False,company_active=False); db.add(stream)
    if stream is not None and stream.active_contract != "DERIVED" and (db.scalar(select(OracleActivitySource.id).where(OracleActivitySource.factory_code==factory_code,OracleActivitySource.badge==badge).limit(1)) or db.scalar(select(OracleActivityMessage.id).where(OracleActivityMessage.factory_code==factory_code,OracleActivityMessage.badge==badge).limit(1))):
        raise HTTPException(409,"Existing derived history cannot be reset")
    if stream.active_contract=="DERIVED" and ((payload.workstation and stream.workstation_active) or (payload.company and stream.company_active)): raise HTTPException(409,"Requested domain already active")
    if payload.workstation:
        if payload.workstation_inside:
            try: Activity(**(payload.activity or {}))
            except (TypeError,ValueError,ContractError) as exc: raise HTTPException(422,"Opening workstation activity incomplete") from exc
        stream.workstation_active=True
    if payload.company:
        if not config.company_time_reviewed: raise HTTPException(409,"Company Time mapping review is required")
        stream.company_active=True
    stream.active_contract,stream.cutover_after="DERIVED",payload.cutover_after
    state=dict(stream.state_json or {}); state.update({"factory":factory_code,"badge":badge,"inside_company":payload.company_inside if payload.company else bool(state.get("inside_company")),"inside_cell":payload.workstation_inside if payload.workstation else bool(state.get("inside_cell")),"activity":payload.activity if payload.workstation and payload.workstation_inside else (None if payload.workstation else state.get("activity")),"last_at":payload.cutover_after.isoformat() if payload.workstation else state.get("last_at"),"company_last_at":payload.cutover_after.isoformat() if payload.company else state.get("company_last_at")}); stream.state_json,stream.last_at=state,(payload.cutover_after if payload.workstation else stream.last_at)
    runtime=db.get(OracleActivitySettings,1)
    if runtime is None: runtime=OracleActivitySettings(id=1,enabled=True,transmission_enabled=False,perimeter_transmission_enabled=False,mapping_revision=config.mapping_revision,cutover_after=payload.cutover_after,activated_at=datetime.now(timezone.utc)); db.add(runtime)
    elif not existing_derived_stream:
        runtime.enabled=True
        runtime.mapping_revision=config.mapping_revision
        runtime.cutover_after=payload.cutover_after
        runtime.activated_at=datetime.now(timezone.utc)
        runtime.transmission_enabled=False
        runtime.workstation_transmission_enabled=False
        runtime.perimeter_transmission_enabled=False
    elif runtime.mapping_revision!=config.mapping_revision or runtime.cutover_after!=payload.cutover_after: raise HTTPException(409,"Other streams use a different mapping revision or boundary")
    else:
        runtime.enabled=True
        # Domain activations never enable transmission; preserve the existing
        # independently disabled controls on an incremental activation.
    _audit(db,actor,"STREAM_DOMAIN_ACTIVATED",{"factory_code":factory_code,"badge":badge,"company":payload.company,"workstation":payload.workstation,"cutover_after":payload.cutover_after.isoformat(),"mapping_revision":payload.mapping_revision,"review_reference":payload.review_reference,"opening_state":state}); db.commit()
    return {"activated":True,"company":stream.company_active,"workstation":stream.workstation_active,"cutover_after":stream.cutover_after,"transmission_enabled":False}

@router.post("/streams/{factory_code}/{badge}/holds")
def set_hold(factory_code:str,badge:str,payload:HoldUpdate,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    stream=db.scalar(select(OracleActivityState).where(OracleActivityState.factory_code==factory_code,OracleActivityState.badge==badge).with_for_update())
    if stream is None: raise HTTPException(404,"Stream not found")
    field="company_blocked_reason" if payload.domain=="COMPANY" else "workstation_blocked_reason"; setattr(stream,field,payload.reason)
    _audit(db,actor,"RECONCILIATION_HOLD_SET",{"factory_code":factory_code,"badge":badge,"domain":payload.domain,"reason":payload.reason,"review_reference":payload.review_reference}); db.commit(); return {"held":True,"domain":payload.domain}

@router.post("/streams/{factory_code}/{badge}/holds/resolve")
def resolve_hold(factory_code:str,badge:str,payload:HoldResolution,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    stream=db.scalar(select(OracleActivityState).where(OracleActivityState.factory_code==factory_code,OracleActivityState.badge==badge).with_for_update())
    if stream is None: raise HTTPException(404,"Stream not found")
    field="company_blocked_reason" if payload.domain=="COMPANY" else "workstation_blocked_reason"
    if not getattr(stream,field): raise HTTPException(409,"No domain hold exists")
    if payload.boundary_at.tzinfo is None or payload.boundary_at.utcoffset() is None: raise HTTPException(422,"Boundary timestamp requires timezone")
    state=dict(stream.state_json or {})
    if payload.domain=="COMPANY": state["inside_company"],state["company_last_at"]=payload.opening_inside,payload.boundary_at.isoformat()
    else:
        if payload.opening_inside:
            try: Activity(**(payload.activity or {}))
            except (TypeError,ValueError,ContractError) as exc: raise HTTPException(422,"Opening activity incomplete") from exc
        boundary=payload.boundary_at
        state["activity"]=payload.activity if payload.opening_inside else None; state["inside_cell"],state["last_at"]=payload.opening_inside,boundary.isoformat()
    stream.state_json=state; setattr(stream,field,None)
    _audit(db,actor,"RECONCILIATION_HOLD_RESOLVED",{"factory_code":factory_code,"badge":badge,"domain":payload.domain,"opening_inside":payload.opening_inside,"activity":payload.activity,"boundary_at":payload.boundary_at.isoformat(),"review_reference":payload.review_reference}); db.commit(); return {"resolved":True,"domain":payload.domain,"opening_state":state}

@router.post("/legacy/dispositions")
def dispose_legacy(payload:LegacyDisposition,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    event=db.scalar(select(TimeEvent).where(TimeEvent.id==payload.event_id).with_for_update())
    if event is None: raise HTTPException(404,"Exact event ID does not exist")
    cutoff=LEGACY_CUTOFF
    if event.delivery_contract!="LEGACY" or event.delivery_status!="PENDING" or event.attempt_count!=0: raise HTTPException(409,"Only never-attempted PENDING legacy records can be dispositioned; conflicts block")
    if db.scalar(select(OracleActivityLegacyDisposition.id).where(OracleActivityLegacyDisposition.event_id==event.id)): raise HTTPException(409,"Immutable disposition already exists")
    created_at=event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=timezone.utc)
    event_at=event.event_datetime if event.event_datetime.tzinfo else event.event_datetime.replace(tzinfo=timezone.utc)
    if payload.disposition=="EXCLUDED_TEST" and not (created_at<cutoff and event_at<cutoff): raise HTTPException(422,"Test exclusion limited to initial pre-cutoff test rows")
    if payload.disposition=="QUARANTINED_HISTORICAL" and not (cutoff<=created_at<OPERATIONAL_COHORT_START): raise HTTPException(422,"Historical quarantine limited to the exact pre-operational capture window")
    if payload.disposition=="RECONCILIATION_HOLD" and not created_at>=OPERATIONAL_COHORT_START: raise HTTPException(422,"Operational hold limited to captures from the operational cohort start")
    now=datetime.now(timezone.utc)
    disposition = OracleActivityLegacyDisposition(event_id=event.id,disposition=payload.disposition,reason=payload.reason,review_reference=payload.review_reference,created_at=now,created_by=actor)
    if payload.disposition in {"EXCLUDED_TEST", "QUARANTINED_HISTORICAL"}:
        disposition.resolution = "KEEP_QUARANTINED"
        disposition.resolution_reason = payload.reason
        disposition.resolution_reference = payload.review_reference
        disposition.resolved_at = now
        disposition.resolved_by = actor
    db.add(disposition)
    _audit(db,actor,"LEGACY_EVENT_DISPOSITIONED",{"event_id":event.id,"disposition":payload.disposition,"reason":payload.reason,"review_reference":payload.review_reference}); db.commit(); return {"event_id":event.id,"dispositioned":True,"delivery_status_unchanged":True}

@router.post("/legacy/dispositions/{event_id}/resolve")
def resolve_legacy_disposition(event_id:str,payload:LegacyDispositionResolution,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    disposition=db.scalar(select(OracleActivityLegacyDisposition).where(OracleActivityLegacyDisposition.event_id==event_id).with_for_update())
    event=db.scalar(select(TimeEvent).where(TimeEvent.id==event_id).with_for_update())
    if disposition is None or event is None: raise HTTPException(404,"Disposition not found")
    if disposition.resolution is not None: raise HTTPException(409,"Legacy disposition resolution is immutable")
    if event.delivery_status in {"RETRY","SENDING","UNKNOWN"} or event.attempt_count != 0:
        raise HTTPException(409,"Delivery conflict or prior attempt prevents disposition release")
    if payload.resolution == "RELEASE_TO_LEGACY_QUEUE" and disposition.disposition != "RECONCILIATION_HOLD":
        raise HTTPException(422,"Only operational reconciliation holds may return to the legacy queue")
    if payload.resolution == "RELEASE_TO_LEGACY_QUEUE" and not payload.replay_approval_reference:
        raise HTTPException(422,"Explicit replay approval reference is required before legacy delivery can resume")
    disposition.resolution=payload.resolution
    disposition.resolution_reason=payload.reason
    disposition.resolution_reference=payload.replay_approval_reference or payload.review_reference
    disposition.resolved_at=datetime.now(timezone.utc)
    disposition.resolved_by=actor
    _audit(db,actor,"LEGACY_DISPOSITION_RESOLVED",{"event_id":event_id,"resolution":payload.resolution,"reason":payload.reason,"review_reference":payload.review_reference,"replay_approval_reference":payload.replay_approval_reference})
    db.commit()
    return {"resolved":True,"resolution":disposition.resolution,"delivery_status_unchanged":True}

@router.get("/legacy/pending")
def legacy_pending(disposition:str|None=None,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    rows=db.execute(select(TimeEvent,OracleActivityLegacyDisposition).outerjoin(OracleActivityLegacyDisposition,OracleActivityLegacyDisposition.event_id==TimeEvent.id).where(TimeEvent.delivery_contract=="LEGACY",TimeEvent.delivery_status.in_(["PENDING","RETRY","SENDING","UNKNOWN"])).order_by(TimeEvent.created_at,TimeEvent.id)).all()
    return [{"event_id":e.id,"person_id":e.person_id,"reporter_id":e.reporter_id,"terminal_code":e.terminal_code,"action_code":e.action_code,"created_at":e.created_at,"event_datetime":e.event_datetime,"delivery_status":e.delivery_status,"attempt_count":e.attempt_count,"disposition":d.disposition if d else None,"review_reference":d.review_reference if d else None,"resolution":d.resolution if d else None,"resolution_reason":d.resolution_reason if d else None} for e,d in rows if disposition is None or (d and d.disposition==disposition)]

@router.put("/transmission")
def transmission(payload:TransmissionUpdate,actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    row=db.scalar(select(OracleActivitySettings).where(OracleActivitySettings.id==1).with_for_update()); config=db.get(OracleActivityAdminConfig,1)
    if payload.enabled:
        if not settings.oracle_activity_enabled: raise HTTPException(409,"Derived planning process gate is disabled")
        automatic = bool(settings.oracle_activity_automatic_factory.strip())
        if automatic:
            from app.services.oracle_activity_outbox import automatic_control
            from app.services.oracle_activity_planner import ContractError
            try:
                row, cutoff = automatic_control(db)
            except ContractError as exc:
                raise HTTPException(409, str(exc)) from exc
            row.enabled = True
            if not row.mapping_revision:
                row.mapping_revision = "MODEL-B-AUTO-V1"
            if row.cutover_after is None:
                row.cutover_after = cutoff
        elif row is None or not row.enabled or config is None:
            raise HTTPException(409,"Reviewed mapping and active streams required")
        if payload.domain == "COMPANY":
            if not settings.oracle_activity_factory_perimeter_enabled: raise HTTPException(409,"Company process gate is disabled")
            if automatic:
                payroll = db.get(OraclePayrollTimeType, "Company Time ES")
                if not settings.oracle_activity_automatic_company or not payroll or not payroll.active:
                    raise HTTPException(409, "Company scope and active Company Time ES catalogue required")
            elif not(config.company_time_reviewed and db.scalar(select(OracleActivityState.id).where(OracleActivityState.company_active.is_(True)).limit(1))):
                raise HTTPException(409,"Reviewed Company mapping and activated Company streams required")
            row.perimeter_transmission_enabled=True
        else:
            if not settings.oracle_activity_transmission_enabled: raise HTTPException(409,"Workstation transmission process gate is disabled")
            if automatic:
                from app.models.terminal import Terminal
                from app.services.oracle_activity_outbox import automatic_terminal
                candidates = db.scalars(select(Terminal).where(
                    Terminal.factory_code == settings.oracle_activity_automatic_factory.strip(),
                    Terminal.terminal_role == "CELL", Terminal.active.is_(True),
                    Terminal.deleted_at.is_(None))).all()
                if not any(automatic_terminal(db, terminal) for terminal in candidates):
                    raise HTTPException(409, "No active cell terminal has a valid Oracle structure mapping")
            elif not db.scalar(select(OracleActivityState.id).where(OracleActivityState.workstation_active.is_(True)).limit(1)):
                raise HTTPException(409,"No Workstation domain is activated")
            row.transmission_enabled=True
            row.workstation_transmission_enabled=True
    elif row:
        if payload.domain == "COMPANY": row.perimeter_transmission_enabled=False
        else:
            row.transmission_enabled=False
            row.workstation_transmission_enabled=False
    _audit(db,actor,"TRANSMISSION_ENABLED" if payload.enabled else "TRANSMISSION_DISABLED",{"domain":payload.domain,"enabled":payload.enabled,"review_reference":payload.review_reference}); db.commit()
    return {"workstation_enabled":bool(row and row.workstation_transmission_enabled),"company_enabled":bool(row and row.perimeter_transmission_enabled)}

@router.get("/audit")
def audit(limit:int=Query(200,ge=1,le=1000),actor:str=Depends(admin_actor),db:Session=Depends(get_db)):
    return [{"id":r.id,"action":r.action,"actor":r.actor,"at":r.at,"detail":r.detail} for r in db.scalars(select(OracleActivityAudit).order_by(OracleActivityAudit.id.desc()).limit(limit)).all()]
