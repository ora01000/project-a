from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from backend.app.db.database import get_connection
from backend.app.db.roles import (
    WHATAP_USERID,
    is_admin_role,
    is_external_userid,
    is_whatap_userid,
)
from backend.app.db.job_datetime import (
    build_sr_num,
    normalize_job_datetime,
    next_sr_sequence,
    now_job_datetime,
)
from backend.app.db.users import User
from backend.app.security.users_field_crypto import decrypt_field

LOGGER = logging.getLogger(__name__)

JOB_STATUS_RECEIVED = 0
JOB_STATUS_APPROVER_ASSIGNED = 1
JOB_STATUS_DIRECT_APPROVED = 2
JOB_STATUS_COMPLETED_SUCCESS = 10
JOB_STATUS_COMPLETED_FAILURE = 11
JOB_STATUS_REJECTED = 12
JOB_STATUS_CANCELLED = 13

JOB_TYPE_AX_INFRA = 1
JOB_TYPE_WHATAP = 2
JOB_TYPE_WORKFLOW = 3
JOB_TYPE_SIGNUP = 10

SIGNUP_ACCESS_REQUEST_JOB_TITLE = "[신규사용자] 접속 권한 신청서"

WHATAP_REQUESTER_EMAIL = "whatap@admin.io"
WHATAP_REQUESTER_DEPART = "Whatap"
WHATAP_JOB_TITLE_PREFIX = "[Whatap 이벤트]"
WHATAP_JOB_TITLE_SUFFIX = "에서 발생한 이벤트 분석(자동)"

JOB_FROM_SQL = """
    FROM jobs j
    LEFT JOIN users ru ON ru.idx = j.requester_idx
    LEFT JOIN users au ON au.idx = j.approver_idx
"""

JOB_SELECT_COLUMNS = """
    j.idx AS idx,
    j.srnum AS srnum,
    j.status_code AS status_code,
    j.job_type AS job_type,
    j.approver_registered_date AS approver_registered_date,
    j.approver_idx AS approver_idx,
    j.job_title AS job_title,
    j.requester_idx AS requester_idx,
    j.requester_email AS requester_email,
    j.requester_depart AS requester_depart,
    j.job_content AS job_content,
    j.request_date AS request_date,
    j.team_id AS team_id,
    j.channel_id AS channel_id,
    j.message_id AS message_id,
    j.received_at AS received_at,
    j.reject_reason AS reject_reason,
    j.drop_reason AS drop_reason,
    j.ai_audit_comment AS ai_audit_comment,
    j.ai_audit_date AS ai_audit_date,
    j.ai_audit_cnt AS ai_audit_cnt,
    j.is_scheduled AS is_scheduled,
    j.scheduled_at AS scheduled_at,
    ru.userid AS requester_userid,
    ru.username AS requester_username,
    ru.depart AS requester_user_depart,
    au.userid AS approver_userid,
    au.username AS approver_username
"""


@dataclass(frozen=True)
class JobRecord:
    idx: int
    srnum: str
    status_code: int
    job_type: int
    approver_registered_date: str | None
    approver_idx: int | None
    job_title: str
    requester_idx: int
    requester_name: str  # computed display name (not stored)
    requester_userid: str  # computed from users join
    requester_email: str
    requester_depart: str
    job_content: str
    request_date: str
    team_id: str
    channel_id: str
    message_id: str
    received_at: str
    reject_reason: str = ""
    drop_reason: str = ""
    ai_audit_comment: str = ""
    ai_audit_date: str | None = None
    ai_audit_cnt: int = 0
    is_scheduled: bool = False
    scheduled_at: str | None = None
    approver_name: str | None = None  # computed from users join
    approver_userid: str | None = None  # computed from users join


@dataclass(frozen=True)
class JobIntakePayload:
    job_title: str
    requester_idx: int
    requester_email: str
    requester_depart: str
    job_content: str
    request_date: str
    team_id: str
    channel_id: str
    message_id: str
    job_type: int = JOB_TYPE_AX_INFRA
    status_code: int = JOB_STATUS_RECEIVED
    approver_idx: int | None = None
    approver_registered_date: str | None = None


def build_requester_display_name(
    *,
    userid: str = "",
    username: str = "",
    depart: str = "",
    requester_email: str = "",
) -> str:
    """Display name for a job requester.

    Prefer ``"{username} {depart}"`` from the joined user. System senders
    (whatap / external) or users without a username fall back to the job's
    contact email, then the username.
    """
    name = (username or "").strip()
    uid = (userid or "").strip()
    if is_whatap_userid(uid) or is_external_userid(uid) or not name:
        return (requester_email or "").strip() or name
    return f"{name} {(depart or '').strip()}".strip()


def _optional_int(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decrypt_user_field(raw: object | None, *, aad: str) -> str:
    text = str(raw or "")
    if not text:
        return ""
    try:
        return decrypt_field(text, aad=aad).strip()
    except Exception:
        LOGGER.exception("Failed to decrypt joined users.%s in jobs query", aad)
        return text.strip()


@dataclass(frozen=True)
class _JoinedUserFields:
    requester_userid: str
    requester_name: str
    approver_userid: str | None
    approver_name: str | None


def _joined_user_fields(row, *, approver_idx: int | None) -> _JoinedUserFields:
    requester_userid = _decrypt_user_field(row["requester_userid"], aad="userid")
    requester_username = _decrypt_user_field(row["requester_username"], aad="username")
    approver_userid = _decrypt_user_field(row["approver_userid"], aad="userid") or None
    approver_username = _decrypt_user_field(row["approver_username"], aad="username")
    return _JoinedUserFields(
        requester_userid=requester_userid,
        requester_name=build_requester_display_name(
            userid=requester_userid,
            username=requester_username,
            depart=str(row["requester_user_depart"] or ""),
            requester_email=str(row["requester_email"] or ""),
        ),
        approver_userid=approver_userid,
        approver_name=(
            (approver_username or approver_userid) if approver_idx is not None else None
        ),
    )


def _optional_stripped_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _row_to_job(row) -> JobRecord:
    approver_registered_date = row["approver_registered_date"]
    approver_idx = _optional_int(row["approver_idx"])
    requester_email = str(row["requester_email"] or "")
    users = _joined_user_fields(row, approver_idx=approver_idx)
    requester_userid = users.requester_userid
    approver_userid = users.approver_userid
    approver_name = users.approver_name
    return JobRecord(
        idx=int(row["idx"]),
        srnum=str(row["srnum"]),
        status_code=int(row["status_code"]),
        job_type=int(row["job_type"] if row["job_type"] is not None else JOB_TYPE_AX_INFRA),
        approver_registered_date=(
            str(approver_registered_date) if approver_registered_date is not None else None
        ),
        approver_idx=approver_idx,
        job_title=str(row["job_title"]),
        requester_idx=int(row["requester_idx"]),
        requester_name=users.requester_name,
        requester_userid=requester_userid,
        requester_email=requester_email,
        requester_depart=str(row["requester_depart"]),
        job_content=str(row["job_content"] or ""),
        request_date=str(row["request_date"]),
        team_id=str(row["team_id"]),
        channel_id=str(row["channel_id"]),
        message_id=str(row["message_id"]),
        received_at=str(row["received_at"]),
        reject_reason=str(row["reject_reason"] or ""),
        drop_reason=str(row["drop_reason"] or ""),
        ai_audit_comment=str(row["ai_audit_comment"] or ""),
        ai_audit_date=_optional_stripped_text(row["ai_audit_date"]),
        ai_audit_cnt=int(row["ai_audit_cnt"] if row["ai_audit_cnt"] is not None else 0),
        is_scheduled=bool(int(row["is_scheduled"] if row["is_scheduled"] is not None else 0)),
        scheduled_at=_optional_stripped_text(row["scheduled_at"]),
        approver_name=approver_name,
        approver_userid=approver_userid,
    )


def get_job_by_idx(database_path: str | Path, idx: int) -> JobRecord | None:
    with get_connection(database_path) as connection:
        row = connection.execute(
            f"""
            SELECT {JOB_SELECT_COLUMNS}
            {JOB_FROM_SQL}
            WHERE j.idx = ?
            """,
            (idx,),
        ).fetchone()
    if row is None:
        return None
    return _row_to_job(row)


def can_view_job(*, job: JobRecord, viewer_idx: int | None, viewer_role: int) -> bool:
    """Admin sees all jobs; general users see requester/approver jobs and Whatap events."""
    if is_admin_role(viewer_role):
        return True
    if int(job.job_type) == JOB_TYPE_SIGNUP:
        return False
    if int(job.job_type) == JOB_TYPE_WHATAP:
        return True
    if viewer_idx is None:
        return False
    if int(job.requester_idx) == int(viewer_idx):
        return True
    return job.approver_idx is not None and int(job.approver_idx) == int(viewer_idx)


def list_jobs(
    database_path: str | Path,
    *,
    status_code: int | None = None,
    min_status_code: int | None = None,
    approver_idx: int | None = None,
    job_type: int | None = None,
    exclude_status_code: int | None = None,
    exclude_job_type: int | None = None,
    viewer_idx: int | None = None,
    viewer_role: int | None = None,
) -> list[JobRecord]:
    clauses: list[str] = []
    params: list[object] = []
    if status_code is not None:
        clauses.append("j.status_code = ?")
        params.append(status_code)
    if min_status_code is not None:
        clauses.append("j.status_code >= ?")
        params.append(min_status_code)
    if exclude_status_code is not None:
        clauses.append("j.status_code != ?")
        params.append(exclude_status_code)
    if job_type is not None:
        clauses.append("j.job_type = ?")
        params.append(job_type)
    if exclude_job_type is not None:
        clauses.append("j.job_type != ?")
        params.append(exclude_job_type)
    if approver_idx is not None:
        clauses.append("j.approver_idx = ?")
        params.append(int(approver_idx))

    if viewer_role is not None and not is_admin_role(viewer_role):
        if viewer_idx is None:
            return []
        # requester, approver, or Whatap event jobs
        clauses.append("(j.requester_idx = ? OR j.approver_idx = ? OR j.job_type = ?)")
        params.extend([int(viewer_idx), int(viewer_idx), JOB_TYPE_WHATAP])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_connection(database_path) as connection:
        rows = connection.execute(
            f"""
            SELECT {JOB_SELECT_COLUMNS}
            {JOB_FROM_SQL}
            {where_sql}
            ORDER BY j.idx DESC
            """,
            params,
        ).fetchall()
    return [_row_to_job(row) for row in rows]


def find_pending_workflow_approval_job(
    database_path: str | Path,
    workflow_uuid: str,
) -> JobRecord | None:
    """Latest open HITL approval job for a workflow (status 0 or 1)."""
    prefix = f"workflow:{workflow_uuid.strip().lower()}:"
    if len(prefix) <= len("workflow:"):
        return None
    with get_connection(database_path) as connection:
        row = connection.execute(
            f"""
            SELECT {JOB_SELECT_COLUMNS}
            {JOB_FROM_SQL}
            WHERE j.job_type = ?
              AND j.status_code IN (?, ?)
              AND j.message_id LIKE ?
            ORDER BY j.idx DESC
            LIMIT 1
            """,
            (
                JOB_TYPE_WORKFLOW,
                JOB_STATUS_RECEIVED,
                JOB_STATUS_APPROVER_ASSIGNED,
                f"{prefix}%",
            ),
        ).fetchone()
    return _row_to_job(row) if row is not None else None


def map_pending_workflow_approval_jobs(
    database_path: str | Path,
) -> dict[str, JobRecord]:
    """workflow_uuid(lower) → latest pending HITL approval job."""
    with get_connection(database_path) as connection:
        rows = connection.execute(
            f"""
            SELECT {JOB_SELECT_COLUMNS}
            {JOB_FROM_SQL}
            WHERE j.job_type = ?
              AND j.status_code IN (?, ?)
              AND j.message_id LIKE 'workflow:%'
            ORDER BY j.idx DESC
            """,
            (
                JOB_TYPE_WORKFLOW,
                JOB_STATUS_RECEIVED,
                JOB_STATUS_APPROVER_ASSIGNED,
            ),
        ).fetchall()
    result: dict[str, JobRecord] = {}
    for row in rows:
        job = _row_to_job(row)
        message_id = (job.message_id or "").strip()
        if not message_id.startswith("workflow:"):
            continue
        parts = message_id.split(":")
        if len(parts) < 3:
            continue
        workflow_uuid = parts[1].strip().lower()
        if not workflow_uuid or workflow_uuid in result:
            continue
        result[workflow_uuid] = job
    return result


# 작업 워크플로 패널(/api/jobs/workflow) 전용: 단계 표시에 쓰는 컬럼만 읽고
# 처리완료/실패 시각은 jobs_result 를 LEFT JOIN 해 한 번에 가져온다(작업별 N+1 조회 제거).
# job_content / ai_audit_comment / jobs_result.result 같은 본문 컬럼은 읽지 않는다.
JOB_WORKFLOW_SELECT_COLUMNS = """
    j.idx AS idx,
    j.srnum AS srnum,
    j.status_code AS status_code,
    j.job_type AS job_type,
    j.approver_registered_date AS approver_registered_date,
    j.approver_idx AS approver_idx,
    j.requester_idx AS requester_idx,
    j.requester_email AS requester_email,
    j.received_at AS received_at,
    j.is_scheduled AS is_scheduled,
    j.scheduled_at AS scheduled_at,
    ru.userid AS requester_userid,
    ru.username AS requester_username,
    ru.depart AS requester_user_depart,
    au.userid AS approver_userid,
    au.username AS approver_username,
    r.complete_date AS result_complete_date
"""

JOB_WORKFLOW_RESULT_JOIN_SQL = f"""
    LEFT JOIN jobs_result r
        ON j.status_code IN ({JOB_STATUS_COMPLETED_SUCCESS}, {JOB_STATUS_COMPLETED_FAILURE})
       AND BTRIM(j.srnum) <> ''
       AND r.srnum = BTRIM(j.srnum)
"""


@dataclass(frozen=True)
class JobWorkflowRow:
    idx: int
    srnum: str
    status_code: int
    job_type: int
    approver_registered_date: str | None
    approver_idx: int | None
    requester_idx: int
    requester_name: str
    requester_userid: str
    received_at: str
    is_scheduled: bool
    scheduled_at: str | None
    approver_name: str | None
    approver_userid: str | None
    # jobs_result.complete_date (처리완료/처리실패 작업만, 결과가 없으면 None)
    result_complete_date: str | None


def _row_to_job_workflow_row(row) -> JobWorkflowRow:
    approver_registered_date = row["approver_registered_date"]
    approver_idx = _optional_int(row["approver_idx"])
    users = _joined_user_fields(row, approver_idx=approver_idx)
    complete_date = row["result_complete_date"]
    return JobWorkflowRow(
        idx=int(row["idx"]),
        srnum=str(row["srnum"]),
        status_code=int(row["status_code"]),
        job_type=int(row["job_type"] if row["job_type"] is not None else JOB_TYPE_AX_INFRA),
        approver_registered_date=(
            str(approver_registered_date) if approver_registered_date is not None else None
        ),
        approver_idx=approver_idx,
        requester_idx=int(row["requester_idx"]),
        requester_name=users.requester_name,
        requester_userid=users.requester_userid,
        received_at=str(row["received_at"]),
        is_scheduled=bool(int(row["is_scheduled"] if row["is_scheduled"] is not None else 0)),
        scheduled_at=_optional_stripped_text(row["scheduled_at"]),
        approver_name=users.approver_name,
        approver_userid=users.approver_userid,
        result_complete_date=str(complete_date) if complete_date is not None else None,
    )


def list_jobs_for_workflow(
    database_path: str | Path,
    *,
    viewer_idx: int | None,
    viewer_role: int,
    exclude_job_type: int | None = None,
) -> list[JobWorkflowRow]:
    clauses: list[str] = []
    params: list[object] = []

    if not is_admin_role(viewer_role):
        if viewer_idx is None:
            return []
        clauses.append("(j.requester_idx = ? OR j.approver_idx = ?)")
        params.extend([int(viewer_idx), int(viewer_idx)])

    if exclude_job_type is not None:
        clauses.append("j.job_type != ?")
        params.append(exclude_job_type)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_connection(database_path) as connection:
        rows = connection.execute(
            f"""
            SELECT {JOB_WORKFLOW_SELECT_COLUMNS}
            {JOB_FROM_SQL}
            {JOB_WORKFLOW_RESULT_JOIN_SQL}
            {where_sql}
            ORDER BY j.idx DESC
            """,
            params,
        ).fetchall()
    return [_row_to_job_workflow_row(row) for row in rows]


def create_job_from_intake(
    database_path: str | Path,
    payload: JobIntakePayload,
) -> JobRecord:
    normalized_request_date = normalize_job_datetime(payload.request_date)
    received_at = now_job_datetime()
    status_code = int(payload.status_code)
    approver_idx = int(payload.approver_idx) if payload.approver_idx is not None else None
    approver_registered_date = payload.approver_registered_date
    if approver_idx is not None and not (approver_registered_date or "").strip():
        approver_registered_date = received_at
    elif approver_idx is None:
        approver_registered_date = None
    else:
        approver_registered_date = str(approver_registered_date).strip() or received_at

    with get_connection(database_path) as connection:
        sequence = next_sr_sequence(connection, normalized_request_date)
        srnum = build_sr_num(normalized_request_date, sequence)
        cursor = connection.execute(
            """
            INSERT INTO jobs (
                srnum,
                status_code,
                job_type,
                approver_registered_date,
                approver_idx,
                job_title,
                requester_email,
                requester_depart,
                job_content,
                request_date,
                requester_idx,
                team_id,
                channel_id,
                message_id,
                received_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                srnum,
                status_code,
                int(payload.job_type),
                approver_registered_date,
                approver_idx,
                payload.job_title.strip(),
                payload.requester_email.strip(),
                payload.requester_depart.strip(),
                payload.job_content,
                normalized_request_date,
                int(payload.requester_idx),
                payload.team_id.strip(),
                payload.channel_id.strip(),
                payload.message_id.strip(),
                received_at,
            ),
        )
        idx = int(cursor.lastrowid)
        connection.commit()

    created = get_job_by_idx(database_path, idx)
    if created is None:
        raise RuntimeError("Failed to load created job record")
    return created


def build_whatap_event_job_title(project_name: str | None) -> str:
    project = (project_name or "").strip() or "unknown"
    title = f"{WHATAP_JOB_TITLE_PREFIX}{project}{WHATAP_JOB_TITLE_SUFFIX}"
    if len(title) <= 300:
        return title
    max_project_len = 300 - len(WHATAP_JOB_TITLE_PREFIX) - len(WHATAP_JOB_TITLE_SUFFIX)
    if max_project_len < 1:
        return title[:300]
    truncated_project = project[:max_project_len]
    return f"{WHATAP_JOB_TITLE_PREFIX}{truncated_project}{WHATAP_JOB_TITLE_SUFFIX}"


def create_whatap_event_job(
    database_path: str | Path,
    *,
    job_title: str,
    job_content: str,
    request_date: str,
) -> JobRecord:
    """Create an auto-approved Whatap event job (job_type=2, status_code=2)."""
    normalized_request_date = normalize_job_datetime(request_date)
    received_at = now_job_datetime()
    approver_registered_at = received_at

    from backend.app.db.users import require_system_user_idx

    whatap_idx = require_system_user_idx(database_path, WHATAP_USERID)

    with get_connection(database_path) as connection:
        sequence = next_sr_sequence(connection, normalized_request_date)
        srnum = build_sr_num(normalized_request_date, sequence)
        cursor = connection.execute(
            """
            INSERT INTO jobs (
                srnum,
                status_code,
                job_type,
                approver_registered_date,
                approver_idx,
                job_title,
                requester_email,
                requester_depart,
                job_content,
                request_date,
                requester_idx,
                team_id,
                channel_id,
                message_id,
                received_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                srnum,
                JOB_STATUS_DIRECT_APPROVED,
                JOB_TYPE_WHATAP,
                approver_registered_at,
                None,
                job_title.strip(),
                WHATAP_REQUESTER_EMAIL,
                WHATAP_REQUESTER_DEPART,
                job_content,
                normalized_request_date,
                whatap_idx,
                "",
                "",
                "",
                received_at,
            ),
        )
        idx = int(cursor.lastrowid)
        connection.commit()

    created = get_job_by_idx(database_path, idx)
    if created is None:
        raise RuntimeError("Failed to load created Whatap job record")
    return created


def create_user_access_request_job(database_path: str | Path, user: User) -> JobRecord:
    """Create a signup access-request job for a pending user."""
    submitted_at = now_job_datetime()
    payload = JobIntakePayload(
        job_title=SIGNUP_ACCESS_REQUEST_JOB_TITLE,
        requester_idx=int(user.idx),
        requester_email=user.email.strip(),
        requester_depart=user.depart.strip(),
        job_content=user.request_reason.strip(),
        request_date=submitted_at,
        team_id="",
        channel_id="",
        message_id="",
        job_type=JOB_TYPE_SIGNUP,
    )
    return create_job_from_intake(database_path, payload)


def approval_target_status_code(job: JobRecord) -> int:
    """Signup / workflow approval jobs complete without helpdesk delegation."""
    if job.job_type in {JOB_TYPE_SIGNUP, JOB_TYPE_WORKFLOW}:
        return JOB_STATUS_COMPLETED_SUCCESS
    return JOB_STATUS_DIRECT_APPROVED


def _approver_display_name(job: JobRecord, *, fallback: str = "") -> str:
    return (job.approver_name or job.approver_userid or "").strip() or fallback


def _requester_display_name(job: JobRecord) -> str:
    return (job.requester_name or job.requester_userid or "").strip()


def _record_signup_job_approval_result(database_path: str | Path, job: JobRecord) -> None:
    from backend.app.db.jobs_result import upsert_job_result

    if job.approver_idx is None:
        raise ValueError("signup job approval result requires approver")

    approver_name = _approver_display_name(job)
    requester_name = _requester_display_name(job)
    result_text = f"{approver_name} 이 {requester_name} 의 접속 권한을 승인완료 하였습니다"
    upsert_job_result(
        database_path,
        srnum=job.srnum,
        result=result_text,
        complete_date=now_job_datetime(),
    )


def _record_workflow_job_approval_result(database_path: str | Path, job: JobRecord) -> None:
    """Persist HITL approval outcome so My Job Results can load jobs_result."""
    from backend.app.db.jobs_result import upsert_job_result

    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return
    approver_name = _approver_display_name(job, fallback="-")
    requester_name = _requester_display_name(job)
    body = (job.job_content or "").strip()
    result_text = (
        f"## 작업 워크플로우 승인 완료\n\n"
        f"- 승인자: **{approver_name}**\n"
        f"- 요청자: **{requester_name}**\n"
        f"- 작업: {job.job_title}\n\n"
    )
    if body:
        result_text = f"{result_text}---\n\n{body}\n"
    upsert_job_result(
        database_path,
        srnum=job.srnum,
        result=result_text.strip(),
        complete_date=now_job_datetime(),
    )


def _finalize_signup_job_approval(database_path: str | Path, job: JobRecord):
    if job.job_type != JOB_TYPE_SIGNUP:
        return None
    from backend.app.services.user_signup import approve_pending_user_for_signup_job

    approved_user = approve_pending_user_for_signup_job(database_path, job)
    _record_signup_job_approval_result(database_path, job)
    return approved_user


def _finalize_workflow_job_approval(database_path: str | Path, job: JobRecord) -> None:
    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return
    _record_workflow_job_approval_result(database_path, job)


def ensure_workflow_job_result(database_path: str | Path, job: JobRecord) -> JobResultRecord | None:
    """Return jobs_result for a workflow job, backfilling approval text when missing."""
    from backend.app.db.jobs_result import JobResultRecord, get_job_result_by_srnum

    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return get_job_result_by_srnum(database_path, job.srnum)
    existing = get_job_result_by_srnum(database_path, job.srnum)
    if existing is not None:
        return existing
    if int(job.status_code) < JOB_STATUS_COMPLETED_SUCCESS:
        return None
    _record_workflow_job_approval_result(database_path, job)
    return get_job_result_by_srnum(database_path, job.srnum)


def assign_job_approver(
    database_path: str | Path,
    idx: int,
    *,
    approver_idx: int,
    status_code: int = JOB_STATUS_APPROVER_ASSIGNED,
) -> JobRecord:
    from backend.app.db.roles import is_hidden_system_user
    from backend.app.db.users import get_user_by_idx

    if approver_idx is None:
        raise ValueError("approver is required")
    approver = get_user_by_idx(database_path, int(approver_idx))
    if approver is None or is_hidden_system_user(approver.userid, approver.role):
        raise ValueError(f"unknown approver idx: {approver_idx}")

    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")
    if existing.approver_idx is not None:
        raise ValueError("approver is already assigned")

    registered_at = now_job_datetime()
    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET approver_idx = ?,
                approver_registered_date = ?,
                status_code = ?
            WHERE idx = ? AND approver_idx IS NULL
            """,
            (int(approver_idx), registered_at, status_code, idx),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("approver is already assigned")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def direct_approve_job(
    database_path: str | Path,
    idx: int,
    *,
    approver_idx: int,
    is_scheduled: bool = False,
    scheduled_at: str | None = None,
) -> JobRecord:
    from backend.app.db.jobs_scheduled import enqueue_scheduled_job

    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")
    target_status = approval_target_status_code(existing)
    schedule_enabled = bool(is_scheduled) and target_status == JOB_STATUS_DIRECT_APPROVED
    normalized_scheduled_at: str | None = None
    if schedule_enabled:
        if not (scheduled_at or "").strip():
            raise ValueError("scheduled_at is required when is_scheduled is true")
        normalized_scheduled_at = normalize_job_datetime(scheduled_at.strip())

    updated = assign_job_approver(
        database_path,
        idx,
        approver_idx=approver_idx,
        status_code=target_status,
    )
    with get_connection(database_path) as connection:
        connection.execute(
            """
            UPDATE jobs
            SET is_scheduled = ?,
                scheduled_at = ?
            WHERE idx = ?
            """,
            (1 if schedule_enabled else 0, normalized_scheduled_at, idx),
        )
        if schedule_enabled:
            enqueue_scheduled_job(connection, idx)
        connection.commit()

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    _finalize_signup_job_approval(database_path, updated)
    _finalize_workflow_job_approval(database_path, updated)
    return updated


def _require_actor_idx(actor_idx: int | None) -> int:
    if actor_idx is None:
        raise ValueError("actor_idx is required")
    return int(actor_idx)


def _require_assigned_reviewer(job: JobRecord, actor_idx: int | None) -> None:
    actor = _require_actor_idx(actor_idx)
    if job.status_code != JOB_STATUS_APPROVER_ASSIGNED:
        raise ValueError("job is not awaiting review")
    if job.approver_idx is None or int(job.approver_idx) != actor:
        raise ValueError("only assigned approver can perform this action")


def approve_assigned_job(
    database_path: str | Path,
    idx: int,
    *,
    actor_idx: int,
    is_scheduled: bool = False,
    scheduled_at: str | None = None,
) -> JobRecord:
    from backend.app.db.jobs_scheduled import enqueue_scheduled_job

    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")
    _require_assigned_reviewer(existing, actor_idx)
    target_status = approval_target_status_code(existing)

    # Signup / workflow jobs complete on approve; scheduling applies to processor jobs only.
    schedule_enabled = bool(is_scheduled) and target_status == JOB_STATUS_DIRECT_APPROVED
    normalized_scheduled_at: str | None = None
    if schedule_enabled:
        if not (scheduled_at or "").strip():
            raise ValueError("scheduled_at is required when is_scheduled is true")
        normalized_scheduled_at = normalize_job_datetime(scheduled_at.strip())

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET status_code = ?,
                is_scheduled = ?,
                scheduled_at = ?
            WHERE idx = ? AND status_code = ? AND approver_idx = ?
            """,
            (
                target_status,
                1 if schedule_enabled else 0,
                normalized_scheduled_at,
                idx,
                JOB_STATUS_APPROVER_ASSIGNED,
                int(actor_idx),
            ),
        )
        if cursor.rowcount == 0:
            connection.rollback()
            raise ValueError("job review state has changed")
        if schedule_enabled:
            enqueue_scheduled_job(connection, idx)
        connection.commit()

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    _finalize_signup_job_approval(database_path, updated)
    _finalize_workflow_job_approval(database_path, updated)
    return updated


def reject_assigned_job(
    database_path: str | Path,
    idx: int,
    *,
    actor_idx: int,
    drop_reason: str = "",
) -> JobRecord:
    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")
    _require_assigned_reviewer(existing, actor_idx)

    normalized_reason = drop_reason.strip()[:200]
    if not normalized_reason:
        raise ValueError("drop_reason is required")

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET status_code = ?,
                reject_reason = ?
            WHERE idx = ? AND status_code = ? AND approver_idx = ?
            """,
            (
                JOB_STATUS_REJECTED,
                normalized_reason,
                idx,
                JOB_STATUS_APPROVER_ASSIGNED,
                int(actor_idx),
            ),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job review state has changed")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def reject_received_job(
    database_path: str | Path,
    idx: int,
    *,
    actor_idx: int,
    drop_reason: str = "",
) -> JobRecord:
    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")

    _require_actor_idx(actor_idx)
    if existing.status_code != JOB_STATUS_RECEIVED:
        raise ValueError("only received jobs can be rejected from intake review")
    if existing.approver_idx is not None:
        raise ValueError("approver is already assigned")

    normalized_reason = drop_reason.strip()[:200]
    if not normalized_reason:
        raise ValueError("drop_reason is required")

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET status_code = ?,
                reject_reason = ?
            WHERE idx = ? AND status_code = ?
              AND approver_idx IS NULL
            """,
            (
                JOB_STATUS_REJECTED,
                normalized_reason,
                idx,
                JOB_STATUS_RECEIVED,
            ),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job reject state has changed")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def update_job_status(
    database_path: str | Path,
    idx: int,
    status_code: int,
    *,
    expected_status: int | None = None,
) -> JobRecord:
    with get_connection(database_path) as connection:
        if expected_status is None:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status_code = ?
                WHERE idx = ?
                """,
                (status_code, idx),
            )
        else:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status_code = ?
                WHERE idx = ? AND status_code = ?
                """,
                (status_code, idx, expected_status),
            )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job status update failed")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def rework_job(
    database_path: str | Path,
    idx: int,
    *,
    actor_idx: int,
) -> JobRecord:
    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")

    actor = _require_actor_idx(actor_idx)
    if existing.approver_idx is None or int(existing.approver_idx) != actor:
        raise ValueError("only assigned approver can rework this job")
    if existing.status_code < JOB_STATUS_COMPLETED_SUCCESS:
        raise ValueError("job is not in a completed state")
    if existing.status_code == JOB_STATUS_CANCELLED:
        raise ValueError("cancelled jobs cannot be reworked")

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET status_code = ?
            WHERE idx = ? AND approver_idx = ? AND status_code >= ? AND status_code != ?
            """,
            (JOB_STATUS_DIRECT_APPROVED, idx, actor, JOB_STATUS_COMPLETED_SUCCESS, JOB_STATUS_CANCELLED),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job rework state has changed")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def cancel_failed_job(
    database_path: str | Path,
    idx: int,
    *,
    actor_idx: int,
    drop_reason: str = "",
) -> JobRecord:
    existing = get_job_by_idx(database_path, idx)
    if existing is None:
        raise ValueError("job not found")

    actor = _require_actor_idx(actor_idx)
    if existing.approver_idx is None or int(existing.approver_idx) != actor:
        raise ValueError("only assigned approver can cancel this job")
    if existing.status_code != JOB_STATUS_COMPLETED_FAILURE:
        raise ValueError("only failed jobs can be cancelled")

    normalized_reason = drop_reason.strip()[:200]
    if not normalized_reason:
        raise ValueError("drop_reason is required")

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET status_code = ?,
                drop_reason = ?
            WHERE idx = ? AND status_code = ? AND approver_idx = ?
            """,
            (
                JOB_STATUS_CANCELLED,
                normalized_reason,
                idx,
                JOB_STATUS_COMPLETED_FAILURE,
                actor,
            ),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job cancel state has changed")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated


def normalize_ai_audit_comment(value: str) -> str:
    return value.strip()


def update_job_ai_audit_comment(
    database_path: str | Path,
    idx: int,
    ai_audit_comment: str,
) -> JobRecord:
    normalized = normalize_ai_audit_comment(ai_audit_comment)
    if not normalized:
        raise ValueError("ai_audit_comment is required")

    audited_at = now_job_datetime()

    with get_connection(database_path) as connection:
        cursor = connection.execute(
            """
            UPDATE jobs
            SET ai_audit_comment = ?,
                ai_audit_cnt = ai_audit_cnt + 1,
                ai_audit_date = ?
            WHERE idx = ?
            """,
            (normalized, audited_at, idx),
        )
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("job not found")

    updated = get_job_by_idx(database_path, idx)
    if updated is None:
        raise RuntimeError("Failed to load updated job record")
    return updated
