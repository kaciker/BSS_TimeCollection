import { dateLabel, Status } from "./monitoringTypes";
import type { EventDetail } from "./monitoringTypes";

function Json({ value }: { value: unknown }) {
  return <pre className="json-view">{JSON.stringify(value, null, 2)}</pre>;
}

function DerivedMessages({ detail }: { detail: EventDetail }) {
  return <>
    <h3>Derived Oracle messages ({detail.derived_messages?.length ?? 0})</h3>
    <p className="muted">Each derived request is separate from the physical punch. Payloads and responses below are the exact stored bytes represented as JSON; ambiguous results require reconciliation.</p>
    {!detail.derived_messages?.length && <p className="empty-state">No derived Oracle messages are linked to this physical punch.</p>}
    {detail.derived_messages?.map(message => <details className="attempt-detail" key={message.id}>
      <summary>#{message.sequence} {message.direction} · {dateLabel(message.event_at)} · {message.delivery_status} · {message.attempt_count} attempts</summary>
      <p>requestNumber: <code>{message.request_number}</code> · Oracle request ID: {message.oracle_request_id ?? "—"} · Oracle event ID: {message.oracle_event_id ?? "—"}</p>
      <p>Mapping revision: <code>{message.mapping_revision}</code> · SHA-256: <code>{message.payload_sha256}</code></p>
      <h4>Frozen request payload</h4><Json value={message.payload} />
      {message.attempts.map(attempt => <details className="attempt-detail" key={attempt.id}>
        <summary>Attempt {attempt.attempt_number} · {dateLabel(attempt.started_at)} · {attempt.result} · HTTP {attempt.http_status ?? "—"}</summary>
        <p>Endpoint: <code>{attempt.endpoint}</code> · Finished: {dateLabel(attempt.finished_at)} · {attempt.duration_ms} ms · retryable {String(attempt.retryable)} · ambiguous {String(attempt.ambiguous)}</p>
        {attempt.error_message && <p className="inline-error">{attempt.error_message}</p>}
        <h5>Recorded request</h5><Json value={attempt.request_payload} /><h5>Recorded response</h5><Json value={attempt.response_payload} />
      </details>)}
    </details>)}
  </>;
}

export function EventInspector({ detail, onClose }: { detail: EventDetail; onClose: () => void }) {
  const event = detail.event;
  const fields: [string, string | number | null | undefined][] = [
    ["Event ID", event.id], ["Request / requestNumber", event.request_number],
    ["Clock", event.terminal_code], ["deviceId", event.device_id],
    [event.identification_method === "KEYPAD" ? "Employee ID" : "RFID Value", event.reporter_id], ["Person ID", event.person_id],
    ["SECURITY_DB person PK", event.source_person_id], ["Credential / card", event.credential_id],
    ["Oracle reporterId", event.oracle_reporter_id], ["Oracle reporterIdType", event.oracle_reporter_id_type],
    ["Oracle mapping issue", event.oracle_mapping_error], ["PayrollTimeType", event.oracle_payroll_time_type],
    ["Oracle WORK_AREA", event.oracle_work_area_code], ["Oracle MACHINE", event.oracle_machine_code], ["Oracle CELL", event.oracle_cell_code], ["Oracle readiness", event.oracle_ready ? "READY" : "UNMAPPED"],
    ["Identification", event.identification_method], ["Action", `${event.action_code} · ${event.action_label}`],
    ["Local supplier event", event.supplier_device_event], ["Oracle supplier event", event.oracle_supplier_event ?? "—"], ["Local effect", event.state_effect],
    ["Event time", dateLabel(event.event_datetime)], ["Time zone", event.event_timezone],
    ["Stored in BSS", dateLabel(event.created_at)], ["Attempts", event.attempt_count],
    ["Last attempt", dateLabel(event.last_attempt_at)], ["Next attempt", dateLabel(event.next_attempt_at)],
    ["Accepted by Oracle", dateLabel(event.sent_at)], ["timeEventRequestId", event.oracle_request_id],
    ["timeEventId", event.oracle_event_id],
  ];
  if (event.event_kind === "PERIMETER") return <section className="admin-card event-inspector" aria-label="Event details">
    <div className="monitor-heading"><div><div className="eyebrow">FACTORY PERIMETER</div><h2>RFID Value {event.reporter_id}</h2></div><button className="secondary" onClick={onClose}>Close details</button></div>
    <p><Status value={detail.derived_messages?.length ? event.delivery_status : "LOCAL_ONLY"} /> · Movimiento perimetral original.</p>
    <dl className="event-fields">{[["Factory",event.factory_code],["Clock",event.terminal_code],["Direction",event.state_effect],["Time",dateLabel(event.event_datetime)],["Correlation ID",event.correlation_id],["Automatic cell EXIT",event.auto_cell_exit_event_id]].map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>)}</dl>
    <details><summary>Complete record stored in BSS</summary><Json value={event} /></details>
    {!!detail.derived_messages?.length && <DerivedMessages detail={detail} />}
  </section>;
  return <section className="admin-card event-inspector" aria-label="Event details">
    <div className="monitor-heading"><div><div className="eyebrow">EVENT DETAILS</div><h2>Person {event.person_id ?? event.reporter_id}</h2></div><button className="secondary" onClick={onClose}>Close details</button></div>
    <p><Status value={event.delivery_status} /> · Oracle {detail.oracle_enabled ? "enabled" : "disabled"}</p>
    <dl className="event-fields">{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>)}</dl>
    <details><summary>Complete record stored in BSS</summary><Json value={event} /></details>
    <h3>Oracle payload preview</h3>
    <p className="muted">Preview using the event identity snapshot and current endpoint configuration; this is not evidence of transmission. requestTimestamp is generated when sending. The actual JSON for each attempt appears below.</p>
    {detail.oracle_payload_preview ? <Json value={detail.oracle_payload_preview} /> : <p className="form-notice">Oracle payload unavailable: {detail.oracle_mapping_error ?? "mapping or identity reconciliation is required"}.</p>}
    <h3>Transmission history ({detail.attempts.length})</h3>
    <p className="muted">SENT indicates HTTP acceptance; subsequent business validation is handled by Oracle.</p>
    {!detail.attempts.length && <p className="empty-state">No legacy transmission attempts. Model B messages are listed below.</p>}
    {detail.attempts.map(attempt => <details className="attempt-detail" key={attempt.id}>
      <summary>Attempt {attempt.attempt_number} · {dateLabel(attempt.started_at)} · {attempt.result} · HTTP {attempt.http_status ?? "—"}</summary>
      <p>Endpoint: <code>{attempt.endpoint}</code></p>
      <p>Finished: {dateLabel(attempt.finished_at)} · Duration: {attempt.duration_ms} ms</p>
      {attempt.error_message && <p className="inline-error">{attempt.error_message}</p>}
      <h4>Recorded request</h4><Json value={attempt.request_payload} />
      <h4>Recorded response</h4><Json value={attempt.response_payload} />
    </details>)}
    <DerivedMessages detail={detail} />
  </section>;
}
