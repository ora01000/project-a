"""Execute a workflow expression sequentially."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from croniter import croniter

from backend.app.config import (
    read_work_node_run_result,
    write_work_node_run_result,
    write_workflow_history_result,
)
from backend.app.db.agentruntime import catalog_agent_id, get_agentruntime_by_idx
from backend.app.db.job_datetime import now_job_datetime
from backend.app.db.jobs import (
    JOB_TYPE_WORKFLOW,
    JobIntakePayload,
    JobRecord,
    assign_job_approver,
    create_job_from_intake,
)
from backend.app.db.users import User, get_user_by_idx, get_user_by_userid
from backend.app.db.workflow import (
    WorkflowForceStopOutcome,
    WorkNodeRecord,
    WorkflowRecord,
    cancel_workflow_approval_jobs,
    close_open_work_node_history_for_run,
    force_stop_workflow_run,
    is_workflow_history_open,
    finish_work_node_history,
    finish_workflow_history,
    get_open_workflow_history,
    get_work_node_by_uuid,
    get_work_node_history_by_idx,
    get_workflow_by_uuid,
    insert_work_node_history,
    insert_workflow_history,
    list_work_node_history,
    mark_work_node_run_finished,
    mark_work_node_run_started,
    mark_workflow_run_finished,
    mark_workflow_run_started,
    parse_merge_work_result_uuids,
    resolve_work_node_upload_userid,
    resolve_workflow_history_userid,
    set_work_node_schedule_wait,
    work_uuids_from_expression,
)
from backend.app.logging.workflow_logger import log_work_node_agent_interaction
from backend.app.notifications.email_sender import (
    load_email_settings_from_db,
    resolve_recipient_email,
    send_markdown_email,
)
from backend.app.services.agent_runtime_client import AgentInvokeRequest
from backend.app.services.k8s_scrape_scheduler import cron_matches_minute
from backend.app.services.workflow_document import parse_workflow_document
from backend.app.services.workflow_graph import FlowToken
from backend.app.timezone import DISPLAY_TIMEZONE, now_display_datetime

logger = logging.getLogger(__name__)

_WORKFLOW_JOB_MESSAGE_RE = re.compile(
    r"^workflow:(?P<uuid>[0-9a-fA-F-]{36}):(?P<index>\d+)(?:\:wnh:(?P<wnh>\d+))?$"
)

# workflow_uuid(lower) → work_node uuid(lower) requested to stop
_stop_requests: dict[str, str] = {}

USER_STOP_REASON = "사용자에 의해 중지되었습니다."


class WorkflowStopRequested(Exception):
    """Raised when an operator stops the currently running work node."""

    def __init__(self, work_uuid: str, *, reason: str = USER_STOP_REASON) -> None:
        self.work_uuid = (work_uuid or "").strip()
        self.reason = reason or USER_STOP_REASON
        super().__init__(self.reason)


def request_work_node_stop(workflow_uuid: str, work_uuid: str) -> None:
    wf = (workflow_uuid or "").strip().lower()
    node = (work_uuid or "").strip().lower()
    if not wf or not node:
        raise ValueError("중지 대상이 올바르지 않습니다.")
    _stop_requests[wf] = node


def clear_work_node_stop(workflow_uuid: str) -> None:
    _stop_requests.pop((workflow_uuid or "").strip().lower(), None)


def is_work_node_stop_requested(workflow_uuid: str, work_uuid: str) -> bool:
    wf = (workflow_uuid or "").strip().lower()
    node = (work_uuid or "").strip().lower()
    if not wf or not node:
        return False
    return _stop_requests.get(wf) == node


def _raise_if_work_node_stopped(workflow_uuid: str, work_uuid: str) -> None:
    if is_work_node_stop_requested(workflow_uuid, work_uuid):
        raise WorkflowStopRequested(work_uuid)


FORCE_STOP_REASON = "사용자에 의해 강제 종료되었습니다."
# How often a running agent invoke re-checks the DB for a stop recorded by another pod.
_DB_STOP_POLL_EVERY = 4  # × 0.5s
_SCHEDULE_WAIT_POLL_SECONDS = 5.0


def _is_run_cancelled(
    database_path: Path | str,
    workflow_uuid: str,
    workflow_history_idx: int,
) -> bool:
    """True once this run's ``workflow_history`` row was closed by someone else.

    The in-memory stop flag only reaches runners in the same process; backend-api
    runs several replicas and cron runs live in the worker, so the DB is the
    shared signal. A transient DB error never cancels a run.
    """
    try:
        if int(workflow_history_idx or 0) > 0:
            return not is_workflow_history_open(database_path, int(workflow_history_idx))
        workflow = get_workflow_by_uuid(database_path, workflow_uuid)
        if workflow is None:
            return True
        return not _is_workflow_run_in_progress(workflow)
    except Exception:
        logger.exception(
            "workflow stop check failed uuid=%s history=%s", workflow_uuid, workflow_history_idx
        )
        return False


def _raise_if_run_stopped(
    database_path: Path | str,
    workflow_uuid: str,
    work_uuid: str,
    workflow_history_idx: int,
) -> None:
    _raise_if_work_node_stopped(workflow_uuid, work_uuid)
    if _is_run_cancelled(database_path, workflow_uuid, workflow_history_idx):
        raise WorkflowStopRequested(work_uuid)


def _close_cancelled_run_leftovers(
    database_path: Path | str,
    *,
    workflow_uuid: str,
    workflow_history_idx: int,
) -> None:
    """Undo rows a runner wrote after a stop was committed (lost race)."""
    try:
        close_open_work_node_history_for_run(
            database_path,
            int(workflow_history_idx or 0),
            end_date=now_job_datetime(),
            success=False,
        )
        cancelled = cancel_workflow_approval_jobs(database_path, workflow_uuid)
        if cancelled:
            logger.info(
                "workflow stopped: cancelled late approval jobs uuid=%s jobs=%s",
                workflow_uuid,
                cancelled,
            )
    except Exception:
        logger.exception("failed to clean up stopped workflow run uuid=%s", workflow_uuid)


def _stopped_run_result(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    steps: list[WorkflowRunStep],
    workflow_history_idx: int,
) -> WorkflowRunResult:
    """Result for a run that noticed (between steps) it was stopped elsewhere."""
    clear_work_node_stop(workflow.uuid)
    _close_cancelled_run_leftovers(
        database_path,
        workflow_uuid=workflow.uuid,
        workflow_history_idx=workflow_history_idx,
    )
    steps.append(
        WorkflowRunStep(kind="end", label="중지", status="failed", detail=USER_STOP_REASON)
    )
    return WorkflowRunResult(
        status="failed",
        message=USER_STOP_REASON,
        workflow=get_workflow_by_uuid(database_path, workflow.uuid) or workflow,
        steps=steps,
    )


def _parse_work_report_addresses(work_report: str) -> list[str]:
    return [part.strip() for part in (work_report or "").split(";") if part.strip()]


async def _maybe_send_work_report_email(
    database_path: Path | str,
    *,
    node: WorkNodeRecord,
    result_content: str,
) -> None:
    targets = _parse_work_report_addresses(node.work_report)
    if not targets:
        return
    try:
        settings = load_email_settings_from_db(database_path)
        if settings is None:
            logger.warning(
                "work_report email skipped uuid=%s: mail settings missing",
                node.uuid,
            )
            return
        recipients: list[str] = []
        for target in targets:
            resolved = resolve_recipient_email(database_path, target)
            if resolved:
                recipients.append(resolved)
            else:
                logger.warning(
                    "work_report recipient unresolved uuid=%s target=%s",
                    node.uuid,
                    target,
                )
        unique = list(dict.fromkeys(recipients))
        if not unique:
            return
        subject = f"[단위작업 결과] {node.work_name}".strip()[:200]
        body = (
            f"## 단위작업 결과 보고\n\n"
            f"- 작업명: **{node.work_name}**\n"
            f"- 작업 UUID: `{node.uuid}`\n\n"
            f"## 결과\n\n"
            f"{(result_content or '(결과 없음)').strip()}\n"
        )
        await send_markdown_email(
            settings=settings,
            to_addresses=unique,
            subject=subject,
            markdown_body=body,
        )
    except Exception:
        logger.exception("work_report email failed uuid=%s", node.uuid)


@dataclass
class WorkflowRunStep:
    kind: str
    label: str
    status: str
    detail: str = ""
    work_uuid: str | None = None


@dataclass
class WorkflowRuntimeNodeStatus:
    """In-memory per-node status for the current run (not persisted in workflow JSON)."""

    work_uuid: str | None
    kind: str
    label: str
    status: str  # pending|running|ok|failed|awaiting|skipped
    detail: str = ""


@dataclass
class WorkflowRunResult:
    status: str  # success | failed | awaiting_approval
    message: str
    workflow: WorkflowRecord | None = None
    steps: list[WorkflowRunStep] = field(default_factory=list)
    runtime_nodes: list[WorkflowRuntimeNodeStatus] = field(default_factory=list)
    job_idx: int | None = None


@dataclass(frozen=True)
class WorkflowJobCursor:
    workflow_uuid: str
    resume_index: int
    work_node_history_idx: int | None = None


def encode_workflow_job_message_id(
    workflow_uuid: str,
    resume_index: int,
    *,
    work_node_history_idx: int | None = None,
) -> str:
    base = f"workflow:{workflow_uuid.strip().lower()}:{int(resume_index)}"
    wnh = int(work_node_history_idx or 0)
    if wnh > 0:
        return f"{base}:wnh:{wnh}"
    return base


def parse_workflow_job_message_id(message_id: str) -> WorkflowJobCursor | None:
    match = _WORKFLOW_JOB_MESSAGE_RE.match((message_id or "").strip())
    if not match:
        return None
    wnh_raw = match.group("wnh")
    return WorkflowJobCursor(
        workflow_uuid=match.group("uuid").lower(),
        resume_index=int(match.group("index")),
        work_node_history_idx=int(wnh_raw) if wnh_raw else None,
    )


def _hitl_info_for_token(
    database_path: Path | str,
    token: FlowToken,
) -> tuple[str, str | None] | None:
    """Return (approver_userid, work_uuid) when token is a HITL step."""
    if token.kind == "hitl":
        userid = (token.userid or "").strip()
        if not userid:
            return None
        return userid, token.work_uuid
    if token.kind == "work" and token.work_uuid:
        node = get_work_node_by_uuid(database_path, token.work_uuid)
        if node is None:
            return None
        if (node.worker or "agent").strip().lower() != "hitl":
            return None
        userid = (node.approver_userid or "").strip()
        if not userid:
            return None
        return userid, node.uuid
    return None


def resolve_awaiting_hitl_from_job(
    *,
    workflow_expression: str,
    message_id: str,
    database_path: Path | str | None = None,
) -> tuple[str, str] | None:
    """Return (graph_node_id, userid) for the HITL token waiting on this job."""
    parsed = parse_workflow_job_message_id(message_id)
    if parsed is None:
        return None
    resume_index = parsed.resume_index
    hitl_index = int(resume_index) - 1
    if hitl_index < 0:
        return None
    tokens = parse_workflow_document(workflow_expression)
    if hitl_index >= len(tokens):
        return None
    token = tokens[hitl_index]
    if database_path is not None:
        info = _hitl_info_for_token(database_path, token)
        if info is None:
            return None
        userid, work_uuid = info
        if work_uuid:
            return f"H:{userid}@{hitl_index}", userid
        return f"H:{userid}@{hitl_index}", userid
    if token.kind != "hitl" or not (token.userid or "").strip():
        return None
    userid = token.userid.strip()
    return f"H:{userid}@{hitl_index}", userid


def resolve_hitl_work_uuid_from_job(
    *,
    database_path: Path | str,
    workflow_expression: str,
    message_id: str,
) -> str | None:
    parsed = parse_workflow_job_message_id(message_id)
    if parsed is None:
        return None
    resume_index = parsed.resume_index
    hitl_index = int(resume_index) - 1
    if hitl_index < 0:
        return None
    tokens = parse_workflow_document(workflow_expression)
    if hitl_index >= len(tokens):
        return None
    info = _hitl_info_for_token(database_path, tokens[hitl_index])
    if info is None:
        return None
    return info[1]


def require_hitl_attachment_ready(database_path: Path | str, job: JobRecord) -> None:
    """Raise ValueError when HITL step requires upload but none is present."""
    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return
    parsed = parse_workflow_job_message_id(job.message_id)
    if parsed is None:
        return
    workflow_uuid = parsed.workflow_uuid
    workflow = get_workflow_by_uuid(database_path, workflow_uuid)
    if workflow is None:
        return
    work_uuid = resolve_hitl_work_uuid_from_job(
        database_path=database_path,
        workflow_expression=workflow.workflow,
        message_id=job.message_id,
    )
    if not work_uuid:
        return
    node = get_work_node_by_uuid(database_path, work_uuid)
    if node is None or not node.upload:
        return
    path = (node.upload_path or "").strip()
    if not path:
        raise ValueError("승인 전에 파일을 업로드해야 합니다.")
    from backend.app.config import resolve_attachment_dir

    directory = resolve_attachment_dir(path)
    if directory is None or not directory.is_dir():
        raise ValueError("업로드된 첨부 디렉터리를 찾을 수 없습니다.")
    has_file = any(child.is_file() for child in directory.iterdir())
    if not has_file:
        raise ValueError("승인 전에 텍스트 파일을 1개 이상 업로드해야 합니다.")


def _diagram_text(
    database_path: Path | str,
    tokens: list[FlowToken],
    work_names: dict[str, str],
) -> str:
    parts: list[str] = []
    for token in tokens:
        if token.kind == "start":
            parts.append("시작(S)")
        elif token.kind == "end":
            parts.append("종료(E)")
        else:
            hitl = _hitl_info_for_token(database_path, token)
            if hitl is not None:
                userid, work_uuid = hitl
                label = work_names.get(work_uuid or "", f"승인(H:{userid})")
                parts.append(label)
            elif token.kind == "work" and token.work_uuid:
                name = work_names.get(token.work_uuid, token.work_uuid[:8])
                parts.append(name)
            else:
                parts.append(token.raw)
    return " → ".join(parts)


def _work_names_for_tokens(
    database_path: Path | str, tokens: list[FlowToken]
) -> dict[str, str]:
    work_names: dict[str, str] = {}
    for token in tokens:
        for key in (token.work_uuid, token.fail_work_uuid):
            if not key:
                continue
            node = get_work_node_by_uuid(database_path, key)
            if node is not None:
                work_names[key] = node.work_name
    return work_names


def _append_previous_result(script: str, previous_result: str, *, use_previous: bool) -> str:
    if not use_previous:
        return script
    prior = (previous_result or "").strip()
    if not prior:
        return script
    return (
        f"{script}\n\n"
        "----- 이전 작업 결과 -----\n"
        f"{prior}"
    )


def _structured_result_message_rules() -> str:
    """Instruct target agents to put Markdown-rich stdout in JSON ``message``."""
    # Keep the outer contract as plain JSON. Do not use Markdown headings in this
    # block — models tend to copy them as the top-level reply and drop success/message.
    return (
        "# 결과 (절대 규칙)\n"
        "1. 최종 응답은 **오직 JSON 객체 하나**여야 합니다. "
        "JSON 바깥에 제목·표·설명·코드펜스를 두지 마세요.\n"
        "2. 최상위 키는 반드시 `success`(boolean)와 `message`(string)입니다.\n"
        "3. Markdown(표, 제목, stdout 코드펜스)은 **오직 `message` 문자열 값 안**에만 넣으세요.\n"
        "4. 응답이 `{`로 시작하지 않거나 `success` 키가 없으면 실패로 처리됩니다.\n"
        "\n"
        "출력 스키마(이 형태만 허용):\n"
        "{\n"
        '  "success": true,\n'
        '  "message": "## 결론\\n정상\\n\\n| Role | 수 |\\n| --- | --- |\\n| worker | 18 |\\n\\n'
        '```text\\noc get nodes ...\\n```"\n'
        "}\n"
        "\n"
        "`message` 내용 가이드 (문자열 내부 전용):\n"
        "- plain 요약만 쓰지 말고, 표/목록 + 원본 stdout을 Markdown으로 정리\n"
        "- stdout은 message 안에서 text 코드펜스로 보존(과도한 생략 금지)\n"
        "- 줄바꿈은 JSON 문자열 이스케이프(`\\n`)로 넣기\n"
        "- HTML 금지\n"
    )


def _wrap_work_script_for_execution(script_type: str, script: str) -> str:
    """Wrap work_script by script_type before sending to target_agent."""
    normalized = (script_type or "").strip().lower()
    if normalized in {
        "yaml",
        "kubectl",
        "oc",
        "virtctl",
        "oc/kubectl",
        "kubectl/virtctl",
        "oc/virtctl",
        "okd",
        "kubevirt",
        "k8s",
        "kubernetes",
    }:
        normalized = "oc/kubectl/virtctl"
    body = script.strip()
    result_contract = _structured_result_message_rules()
    if normalized == "oc/kubectl/virtctl":
        return (
            "다음 스크립트를 run_cli 도구로 oc/kubectl/virtctl 명령을 실행하여 수행하고 "
            "정의된 결과 JSON 형식에 맞춰 응답하세요.\n"
            "-------------\n"
            "# 수행 스크립트\n"
            f"{body}\n"
            "-------------\n"
            f"{result_contract}"
        )
    if normalized == "ansible":
        return (
            "다음 스크립트를 ansible 관련 도구로 수행하고 "
            "정의된 결과 JSON 형식에 맞춰 응답하세요.\n"
            "-------------\n"
            "# 수행 스크립트\n"
            f"{body}\n"
            "-------------\n"
            f"{result_contract}"
        )
    if normalized == "cli":
        return (
            "다음 bash/cli 스크립트를 수행하고 "
            "정의된 결과 JSON 형식에 맞춰 응답하세요.\n"
            "-------------\n"
            "# 수행 스크립트\n"
            f"{body}\n"
            "-------------\n"
            f"{result_contract}"
        )
    # prompt: as-is (natural-language reply; no structured wrap).
    return body


def _build_agent_message(
    node: WorkNodeRecord,
    previous_result: str,
    *,
    attachment_text: str = "",
) -> str:
    script = (node.work_script or "").strip()
    if not script:
        raise ValueError(f"작업 스크립트가 비어 있습니다: {node.work_name}")
    wrapped = _wrap_work_script_for_execution(node.script_type, script)
    message = _append_previous_result(
        wrapped,
        previous_result,
        use_previous=bool(node.use_previous_work_result),
    )
    attach = (attachment_text or "").strip()
    if attach:
        message = f"{message}\n\n----- 승인 단계 업로드 파일 -----\n{attach}"
    return message


def _read_attachment_bundle(upload_path: str) -> str:
    """Load text file listing + contents from an attachment directory path."""
    from backend.app.config import resolve_attachment_dir

    directory = resolve_attachment_dir(upload_path)
    if directory is None or not directory.is_dir():
        return ""
    chunks: list[str] = []
    files = sorted(path for path in directory.iterdir() if path.is_file())
    if not files:
        return f"(디렉터리 비어 있음: {directory})"
    names = ", ".join(path.name for path in files)
    chunks.append(f"경로: {directory}")
    chunks.append(f"파일 목록: {names}")
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            chunks.append(f"\n## {path.name}\n(텍스트로 읽을 수 없는 파일)")
            continue
        chunks.append(f"\n## {path.name}\n{text}")
    return "\n".join(chunks)


def _attachment_context_from_previous_hitl(
    database_path: Path | str,
    tokens: list[FlowToken],
    current_index: int,
) -> str:
    """Use the immediately preceding HITL node's upload_path when present."""
    for token in reversed(tokens[: max(0, current_index)]):
        info = _hitl_info_for_token(database_path, token)
        if info is None:
            continue
        _userid, work_uuid = info
        if not work_uuid:
            return ""
        node = get_work_node_by_uuid(database_path, work_uuid)
        if node is None:
            return ""
        if not node.upload:
            return ""
        return _read_attachment_bundle(node.upload_path)
    return ""


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None

    def _loads_object(candidate: str) -> dict[str, Any] | None:
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    # Prefer whole-string / brace-slice parse first so Markdown fences inside
    # JSON string values (e.g. message with ```text) are not treated as wrappers.
    direct = _loads_object(text)
    if direct is not None:
        return direct
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        sliced = _loads_object(text[start : end + 1])
        if sliced is not None:
            return sliced

    # Fallback: explicit ```json ... ``` wrapper only (not bare ```).
    fenced = re.search(
        r"```json\s*([\s\S]*?)```",
        text,
        flags=re.IGNORECASE,
    )
    if fenced and fenced.group(1):
        inner = fenced.group(1).strip()
        loaded = _loads_object(inner)
        if loaded is not None:
            return loaded
        start = inner.find("{")
        end = inner.rfind("}")
        if start >= 0 and end > start:
            return _loads_object(inner[start : end + 1])
    return None


def _coerce_success_flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "ok", "success", "성공", "통과"}:
            return True
        if normalized in {"false", "0", "no", "fail", "failed", "실패"}:
            return False
    return None


def _normalize_structured_script_type(script_type: str) -> str:
    normalized = (script_type or "").strip().lower()
    if normalized in {
        "yaml",
        "kubectl",
        "oc",
        "virtctl",
        "oc/kubectl",
        "kubectl/virtctl",
        "oc/virtctl",
        "okd",
        "kubevirt",
        "k8s",
        "kubernetes",
    }:
        return "oc/kubectl/virtctl"
    return normalized


def _assert_structured_work_success(script_type: str, content: str) -> None:
    """For non-prompt script types, require JSON ``success: true``; otherwise raise."""
    normalized = _normalize_structured_script_type(script_type)
    if normalized not in {"oc/kubectl/virtctl", "ansible", "cli"}:
        return
    payload = _extract_json_object(content)
    if payload is None:
        raise ValueError("작업 결과 JSON을 파싱하지 못했습니다.")
    flag = _coerce_success_flag(payload.get("success"))
    if flag is None:
        raise ValueError("작업 결과에 success 필드가 없습니다.")
    if flag:
        return
    message = str(payload.get("message") or "").strip() or "작업 수행 결과가 success=false 입니다."
    raise ValueError(message[:200])


def _script_type_uses_structured_result(script_type: str) -> bool:
    normalized = _normalize_structured_script_type(script_type)
    return normalized in {"oc/kubectl/virtctl", "ansible", "cli"}


def _format_markdown_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    keys: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row.keys():
            name = str(key)
            if name not in seen:
                seen.add(name)
                keys.append(name)
    if not keys:
        return ""

    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        return text.replace("|", "\\|").replace("\n", " ").strip()

    header = "| " + " | ".join(keys) + " |"
    separator = "| " + " | ".join("---" for _ in keys) + " |"
    body = [
        "| " + " | ".join(cell(row.get(key)) for key in keys) + " |"
        for row in rows
    ]
    return "\n".join([header, separator, *body])


def _polish_message_paragraphs(message: str) -> str:
    """Normalize whitespace into readable paragraphs without dumping JSON."""
    text = (message or "").strip()
    if not text:
        return ""
    nested = _extract_json_object(text)
    if nested is not None and isinstance(nested.get("message"), str):
        inner = nested["message"].strip()
        if inner:
            text = inner
    # Preserve Markdown tables, code fences, and headings as-is.
    if (
        ("|" in text and "\n" in text)
        or "```" in text
        or re.search(r"(?m)^#{1,6}\s+\S", text)
    ):
        return text
    lines = [line.rstrip() for line in text.splitlines()]
    compacted: list[str] = []
    blank_pending = False
    for line in lines:
        if not line.strip():
            blank_pending = True
            continue
        if compacted and blank_pending:
            compacted.append("")
        compacted.append(line.strip())
        blank_pending = False
    return "\n".join(compacted).strip()


def _humanize_structured_payload(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    message = _polish_message_paragraphs(str(payload.get("message") or ""))
    if message:
        parts.append(message)

    for key in ("rows", "data", "items", "results", "table"):
        value = payload.get(key)
        if (
            isinstance(value, list)
            and value
            and all(isinstance(item, dict) for item in value)
        ):
            table = _format_markdown_table(value)
            if table:
                parts.append(table)
            break

    extras: list[str] = []
    skip = {"success", "message", "rows", "data", "items", "results", "table"}
    for key, value in payload.items():
        if key in skip or isinstance(value, (dict, list)):
            continue
        text = str(value).strip()
        if text:
            extras.append(f"- **{key}**: {text}")
    if extras:
        parts.append("\n".join(extras))

    if parts:
        return "\n\n".join(parts).strip()

    flag = _coerce_success_flag(payload.get("success"))
    if flag is True:
        return "작업이 성공적으로 완료되었습니다."
    if flag is False:
        return "작업이 실패했습니다."
    return "작업 결과를 정리할 수 없습니다."


def _format_structured_work_result(script_type: str, content: str) -> str:
    """Turn structured agent JSON into message-centric display text for storage/UI."""
    raw = (content or "").strip()
    if not raw:
        return ""
    if not _script_type_uses_structured_result(script_type):
        return raw
    payload = _extract_json_object(raw)
    if payload is None:
        return raw
    return _humanize_structured_payload(payload)


async def _await_work_node_schedule_if_needed(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    workflow_uuid: str = "",
    workflow_history_idx: int = 0,
) -> None:
    """Block until the one-shot clock time when ``node.cron`` is enabled.

    Schedule applies only while a workflow run is executing this node.
    """
    if not node.cron:
        return
    expr = (node.cron_expr or "").strip()
    if not expr:
        return

    set_work_node_schedule_wait(database_path, node.uuid, waiting=True)
    logger.info(
        "workflow work_node schedule wait uuid=%s name=%s cron_expr=%s",
        node.uuid,
        node.work_name,
        expr,
    )
    try:
        while True:
            if workflow_uuid:
                _raise_if_run_stopped(
                    database_path, workflow_uuid, node.uuid, workflow_history_idx
                )
            now = now_display_datetime()
            minute_now = now.astimezone(DISPLAY_TIMEZONE).replace(second=0, microsecond=0)
            if cron_matches_minute(expr, minute_now):
                return
            try:
                iterator = croniter(expr, minute_now)
                nxt = iterator.get_next(datetime)
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"잘못된 스케줄 표현식입니다: {expr}") from exc
            if nxt.tzinfo is None:
                nxt = nxt.replace(tzinfo=DISPLAY_TIMEZONE)
            else:
                nxt = nxt.astimezone(DISPLAY_TIMEZONE)
            delay = (nxt - now).total_seconds()
            if delay <= 0:
                return
            await asyncio.sleep(min(delay, _SCHEDULE_WAIT_POLL_SECONDS))
    finally:
        set_work_node_schedule_wait(database_path, node.uuid, waiting=False)


def _resolve_invoke_agent_id(database_path: Path | str, target_agent: int) -> str:
    if int(target_agent) <= 0:
        raise ValueError("대상 에이전트가 지정되지 않았습니다.")
    record = get_agentruntime_by_idx(database_path, int(target_agent))
    if record is None:
        raise ValueError(f"대상 에이전트를 찾을 수 없습니다 (idx={target_agent}).")
    agent_id = catalog_agent_id(record).strip() or record.agent_id.strip()
    if not agent_id:
        raise ValueError(f"에이전트 ID가 비어 있습니다 (idx={target_agent}).")
    return agent_id


def _safe_log_work_node(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    agent_id: str = "",
    input_message: str = "",
    output_message: str = "",
    workflow_uuid: str = "",
    event: str | None = None,
    fail_reason: str | None = None,
    status: str | None = None,
    tools_used: list | None = None,
) -> None:
    try:
        userid = resolve_work_node_upload_userid(database_path, node.owner)
        log_work_node_agent_interaction(
            userid=userid,
            work_uuid=node.uuid,
            agent_id=agent_id,
            input_message=input_message,
            output_message=output_message,
            tools_used=tools_used,
            workflow_uuid=workflow_uuid or None,
            event=event,
            fail_reason=fail_reason,
            status=status,
        )
    except Exception:
        logger.exception(
            "failed to write work_node agent log uuid=%s workflow=%s event=%s",
            node.uuid,
            workflow_uuid,
            event,
        )


def _mark_work_node_failed(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    fail_reason: str,
    workflow_uuid: str = "",
    agent_id: str = "",
    input_message: str = "",
    output_message: str = "",
) -> None:
    reason = (fail_reason or "").strip()[:200]
    mark_work_node_run_finished(
        database_path, node.uuid, success=False, fail_reason=reason
    )
    _safe_log_work_node(
        database_path,
        node,
        agent_id=agent_id,
        input_message=input_message,
        output_message=output_message or reason,
        workflow_uuid=workflow_uuid,
        event="failure",
        fail_reason=reason,
        status="failed",
    )


async def _invoke_work_node(
    *,
    database_path: Path | str,
    agent_runtime: Any,
    node: WorkNodeRecord,
    message: str,
    workflow_uuid: str = "",
    is_prod: int | None = None,
    workflow_history_idx: int = 0,
) -> str:
    agent_id = _resolve_invoke_agent_id(database_path, node.target_agent)
    invoke_coro = agent_runtime.invoke(
        AgentInvokeRequest(
            agent_id=agent_id,
            message=message,
            session_id=f"workflow-{node.uuid}",
            agentruntime_idx=int(node.target_agent),
            is_prod=is_prod,
        )
    )
    try:
        if not workflow_uuid:
            result = await invoke_coro
        else:
            task = asyncio.ensure_future(invoke_coro)
            try:
                ticks = 0
                while not task.done():
                    if ticks % _DB_STOP_POLL_EVERY == 0:
                        _raise_if_run_stopped(
                            database_path, workflow_uuid, node.uuid, workflow_history_idx
                        )
                    else:
                        _raise_if_work_node_stopped(workflow_uuid, node.uuid)
                    ticks += 1
                    done, _ = await asyncio.wait({task}, timeout=0.5)
                    if done:
                        break
                result = await task
            except WorkflowStopRequested:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                _safe_log_work_node(
                    database_path,
                    node,
                    agent_id=agent_id,
                    input_message=message,
                    output_message=USER_STOP_REASON,
                    workflow_uuid=workflow_uuid,
                    event="stopped",
                    status="failed",
                )
                raise
        content = str(getattr(result, "content", "") or "").strip()
        if not content:
            reason = "에이전트 응답이 비어 있습니다."
            _safe_log_work_node(
                database_path,
                node,
                agent_id=agent_id,
                input_message=message,
                output_message="",
                workflow_uuid=workflow_uuid,
                event="empty_response",
                status="failed",
            )
            raise ValueError(reason)
        if workflow_uuid:
            _raise_if_run_stopped(
                database_path, workflow_uuid, node.uuid, workflow_history_idx
            )
        _safe_log_work_node(
            database_path,
            node,
            agent_id=agent_id,
            input_message=message,
            output_message=content,
            workflow_uuid=workflow_uuid,
            status="ok",
            tools_used=list(getattr(result, "tools_used", None) or []),
        )
        return content
    except WorkflowStopRequested:
        raise
    except Exception:
        # empty_response already logged; other invoke errors are logged with
        # last_fail_reason in the caller via _mark_work_node_failed.
        raise


def _open_workflow_history_idx(database_path: Path | str, workflow_uuid: str) -> int:
    """Resolve the in-progress ``workflow_history.idx`` of a workflow (0 when absent)."""
    try:
        history = get_open_workflow_history(database_path, workflow_uuid)
    except Exception:
        logger.exception("failed to resolve open workflow_history uuid=%s", workflow_uuid)
        return 0
    return int(history.idx) if history is not None else 0


def _executor_user_idx(requester: User | None) -> int:
    return int(getattr(requester, "idx", 0) or 0) or 1


def _start_work_node_history(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    workflow_history_idx: int,
    start_date: str,
    user_idx: int,
) -> int:
    """Open a ``work_node_history`` row for this run; return its idx (0 on failure)."""
    if int(workflow_history_idx or 0) <= 0:
        return 0
    try:
        history = insert_work_node_history(
            database_path,
            work_uuid=node.uuid,
            start_date=start_date,
            workflow_history_idx=int(workflow_history_idx),
            user_idx=int(user_idx or 0) or 1,
        )
    except Exception:
        logger.exception("failed to insert work_node_history uuid=%s", node.uuid)
        return 0
    return int(history.idx)


def _close_work_node_history(
    database_path: Path | str,
    work_node_history_idx: int,
    *,
    end_date: str,
    success: bool,
) -> None:
    if int(work_node_history_idx or 0) <= 0:
        return
    try:
        finish_work_node_history(
            database_path,
            int(work_node_history_idx),
            end_date=end_date,
            success=success,
        )
    except Exception:
        logger.exception(
            "failed to finish work_node_history idx=%s", work_node_history_idx
        )


def _close_pending_work_node_history(
    database_path: Path | str,
    work_node_history_idx: int,
    *,
    success: bool,
) -> None:
    """Close a still-open history row referenced by an approval job cursor."""
    idx = int(work_node_history_idx or 0)
    if idx <= 0:
        return
    try:
        history = get_work_node_history_by_idx(database_path, idx)
    except Exception:
        logger.exception("failed to load work_node_history idx=%s", idx)
        return
    if history is None or (history.end_date or "").strip():
        return
    _close_work_node_history(
        database_path, idx, end_date=now_job_datetime(), success=success
    )


def _close_open_work_node_history_for_node(
    database_path: Path | str,
    *,
    work_uuid: str,
    workflow_history_idx: int,
    success: bool,
) -> None:
    """Close the newest still-open history row of a node within the current run."""
    if int(workflow_history_idx or 0) <= 0:
        return
    try:
        histories = list_work_node_history(
            database_path, work_uuid, workflow_history_idx=int(workflow_history_idx)
        )
    except Exception:
        logger.exception("failed to list work_node_history uuid=%s", work_uuid)
        return
    for history in histories:
        if (history.end_date or "").strip():
            continue
        _close_work_node_history(
            database_path, history.idx, end_date=now_job_datetime(), success=success
        )
        return


def _store_work_node_run_result(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    workflow_uuid: str,
    workflow_history_idx: int,
    work_node_history_idx: int,
    content: str,
) -> None:
    """Persist the run-scoped result under ``{workflow}/{node}/{wh_idx}/{wnh_idx}``."""
    if int(workflow_history_idx or 0) <= 0 or int(work_node_history_idx or 0) <= 0:
        return
    try:
        write_work_node_run_result(
            workflow_uuid,
            node.uuid,
            int(workflow_history_idx),
            int(work_node_history_idx),
            userid=resolve_work_node_upload_userid(database_path, node.owner),
            content=content,
        )
    except (ValueError, OSError):
        logger.exception("failed to write work_node run result uuid=%s", node.uuid)


def _finalize_user_stop(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    tokens: list[FlowToken],
    node: WorkNodeRecord,
    steps: list[WorkflowRunStep],
    requester: User | None,
    workflow_history_idx: int = 0,
    work_node_history_idx: int = 0,
) -> WorkflowRunResult:
    reason = USER_STOP_REASON
    clear_work_node_stop(workflow.uuid)
    history_idx = int(workflow_history_idx or 0) or _open_workflow_history_idx(
        database_path, workflow.uuid
    )
    current_node = get_work_node_by_uuid(database_path, node.uuid) or node
    if _is_work_node_run_in_progress(current_node):
        _mark_work_node_failed(
            database_path,
            node,
            fail_reason=reason,
            workflow_uuid=workflow.uuid,
            output_message=reason,
        )
    # else: stop API already marked DB and logged last_fail_reason.
    stopped_node = get_work_node_by_uuid(database_path, node.uuid) or current_node
    _close_work_node_history(
        database_path,
        work_node_history_idx,
        end_date=(stopped_node.last_end_date or "").strip() or now_job_datetime(),
        success=False,
    )
    if not any(
        step.work_uuid == node.uuid and step.status == "failed" and step.detail == reason
        for step in steps
    ):
        steps.append(
            WorkflowRunStep(
                kind="work",
                label=node.work_name,
                status="failed",
                detail=reason,
                work_uuid=node.uuid,
            )
        )
    current_wf = get_workflow_by_uuid(database_path, workflow.uuid) or workflow
    wf_end = (current_wf.last_end_date or "").strip()
    if not wf_end:
        finished = _finish_workflow_with_history(
            database_path,
            workflow=workflow,
            tokens=tokens,
            success=False,
            requester=requester,
            workflow_history_idx=history_idx,
        )
    else:
        finished = current_wf
    return WorkflowRunResult(
        status="failed",
        message=reason,
        workflow=finished or get_workflow_by_uuid(database_path, workflow.uuid),
        steps=steps,
    )


def _load_node_result_text(
    database_path: Path | str,
    node: WorkNodeRecord,
    *,
    workflow_uuid: str = "",
    workflow_history_idx: int = 0,
) -> str:
    """Load the newest run-scoped ``result.out`` for this node in the current history."""
    wh = int(workflow_history_idx or 0)
    if not workflow_uuid or wh <= 0:
        return ""
    try:
        histories = list_work_node_history(
            database_path, node.uuid, workflow_history_idx=wh
        )
    except Exception:
        logger.exception("failed to list work_node_history uuid=%s", node.uuid)
        return ""
    userid = resolve_work_node_upload_userid(database_path, node.owner)
    for history in histories:
        try:
            content = read_work_node_run_result(
                workflow_uuid,
                node.uuid,
                wh,
                int(history.idx),
                userid=userid,
            )
        except (ValueError, OSError):
            continue
        if content and content.strip():
            return content.strip()
    return ""


def _previous_result_before_index(
    database_path: Path | str,
    tokens: list[FlowToken],
    index: int,
    *,
    workflow_uuid: str = "",
    workflow_history_idx: int = 0,
) -> str:
    for token in reversed(tokens[: max(0, index)]):
        if token.kind != "work" or not token.work_uuid:
            continue
        node = get_work_node_by_uuid(database_path, token.work_uuid)
        if node is None:
            continue
        text = _load_node_result_text(
            database_path,
            node,
            workflow_uuid=workflow_uuid,
            workflow_history_idx=workflow_history_idx,
        )
        if text:
            return text
    return ""


async def _notify_hitl_approval(
    *,
    database_path: Path | str,
    workflow: WorkflowRecord,
    requester: User,
    approver_userid: str,
    diagram: str,
    previous_result: str,
    resume_index: int,
    workflow_history_idx: int = 0,
    hitl_work_uuid: str | None = None,
) -> int:
    approver = get_user_by_userid(database_path, approver_userid)
    if approver is None:
        raise ValueError(f"승인자를 찾을 수 없습니다: {approver_userid}")

    work_node_history_idx = 0
    if hitl_work_uuid:
        hitl_node = get_work_node_by_uuid(database_path, hitl_work_uuid)
        if hitl_node is not None:
            work_node_history_idx = _start_work_node_history(
                database_path,
                hitl_node,
                workflow_history_idx=workflow_history_idx,
                start_date=now_job_datetime(),
                user_idx=_executor_user_idx(requester),
            )

    result_heading, result_body = _hitl_approval_result_section(
        database_path,
        workflow=workflow,
        workflow_history_idx=workflow_history_idx,
        previous_result=previous_result,
    )
    title = f"[작업 워크플로우] {workflow.workflow_name} - 승인을 요청합니다."
    body_md = (
        f"## 작업 워크플로우 승인 요청\n\n"
        f"- 작업 워크플로우: **{workflow.workflow_name}**\n"
        f"- 요청자: {requester.username or requester.userid}\n"
        f"- 단계:\n\n```\n{diagram}\n```\n\n"
        f"## {result_heading}\n\n"
        f"{result_body}\n"
    )
    job = create_job_from_intake(
        database_path,
        JobIntakePayload(
            job_title=title[:300],
            requester_idx=int(requester.idx),
            requester_email=(requester.email or "").strip() or f"{requester.userid}@local",
            requester_depart=(requester.depart or "").strip() or "-",
            job_content=body_md,
            request_date=now_job_datetime(),
            team_id="",
            channel_id="",
            message_id=encode_workflow_job_message_id(
                workflow.uuid,
                resume_index,
                work_node_history_idx=work_node_history_idx,
            ),
            job_type=JOB_TYPE_WORKFLOW,
        ),
    )
    if _is_run_cancelled(database_path, workflow.uuid, workflow_history_idx):
        # Stopped while the approval job was being created: the stop's cancel
        # already ran, so cancel this late job too and skip notifying.
        raise WorkflowStopRequested(hitl_work_uuid or "")
    try:
        assign_job_approver(database_path, job.idx, approver_idx=int(approver.idx))
    except ValueError as exc:
        logger.warning("workflow HITL approver assign failed job=%s: %s", job.idx, exc)

    try:
        settings = load_email_settings_from_db(database_path)
        recipient = resolve_recipient_email(database_path, approver_userid)
        if settings is not None and recipient:
            await send_markdown_email(
                settings=settings,
                to_addresses=[recipient],
                subject=title,
                markdown_body=body_md,
            )
        else:
            logger.warning(
                "workflow HITL email skipped workflow=%s approver=%s",
                workflow.uuid,
                approver_userid,
            )
    except Exception:
        logger.exception(
            "workflow HITL email failed workflow=%s approver=%s",
            workflow.uuid,
            approver_userid,
        )
    return job.idx


def _last_run_result_content(
    database_path: Path | str,
    tokens: list[FlowToken],
    *,
    workflow_uuid: str,
    workflow_history_idx: int,
) -> str:
    """Last run-scoped ``work_node_history`` result recorded for this workflow run."""
    if int(workflow_history_idx or 0) <= 0:
        return ""
    for token in reversed(tokens):
        if token.kind != "work" or not token.work_uuid:
            continue
        node = get_work_node_by_uuid(database_path, token.work_uuid)
        if node is None:
            continue
        content = _load_node_result_text(
            database_path,
            node,
            workflow_uuid=workflow_uuid,
            workflow_history_idx=workflow_history_idx,
        )
        if content:
            return content
    return ""


def _merged_run_result_content(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    workflow_history_idx: int,
) -> str:
    """Merge run-scoped results for uuids listed in ``workflow.merge_work_result``."""
    uuids = parse_merge_work_result_uuids(workflow.merge_work_result)
    if not uuids or int(workflow_history_idx or 0) <= 0:
        return ""
    sections: list[str] = []
    for work_uuid in uuids:
        node = get_work_node_by_uuid(database_path, work_uuid)
        if node is None:
            continue
        body = _load_node_result_text(
            database_path,
            node,
            workflow_uuid=workflow.uuid,
            workflow_history_idx=workflow_history_idx,
        )
        if not body:
            continue
        title = (node.work_name or work_uuid).strip() or work_uuid
        sections.append(f"## {title}\n\n{body}")
    return "\n\n".join(sections).strip()


def _hitl_approval_result_section(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    workflow_history_idx: int,
    previous_result: str,
) -> tuple[str, str]:
    """Build HITL job result section: merge first when configured, else last work result."""
    if parse_merge_work_result_uuids(workflow.merge_work_result):
        merged = _merged_run_result_content(
            database_path,
            workflow=workflow,
            workflow_history_idx=workflow_history_idx,
        )
        if merged.strip():
            return ("취합 결과", merged.strip())
    prior = (previous_result or "").strip()
    return ("이전 작업 결과", prior or "(결과 없음)")


def _record_workflow_history_on_end(
    database_path: Path | str,
    *,
    workflow_uuid: str,
    tokens: list[FlowToken],
    success: bool,
    workflow_history_idx: int = 0,
    user_idx: int = 1,
) -> None:
    """Close the ``workflow_history`` row opened at run start and snapshot its result."""
    history_idx = int(workflow_history_idx or 0) or _open_workflow_history_idx(
        database_path, workflow_uuid
    )
    if history_idx <= 0:
        logger.warning(
            "workflow_history row missing on run end uuid=%s", workflow_uuid
        )
        return
    finished = get_workflow_by_uuid(database_path, workflow_uuid)
    if finished is None:
        return
    try:
        history = finish_workflow_history(
            database_path,
            history_idx,
            end_date=finished.last_end_date,
            success=success,
        )
    except Exception:
        logger.exception("failed to finish workflow_history uuid=%s", workflow_uuid)
        return
    _snapshot_workflow_history_result(
        database_path,
        workflow=finished,
        tokens=tokens,
        workflow_history_idx=history_idx,
        user_idx=int(history.user_idx if history is not None else user_idx) or 1,
    )


def _snapshot_workflow_history_result(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    tokens: list[FlowToken],
    workflow_history_idx: int,
    user_idx: int,
) -> None:
    """Write the run's merged/last result file next to its ``workflow_history`` row."""
    history_idx = int(workflow_history_idx or 0)
    if history_idx <= 0:
        return
    try:
        userid = resolve_workflow_history_userid(database_path, int(user_idx or 1) or 1)
        content = _merged_run_result_content(
            database_path,
            workflow=workflow,
            workflow_history_idx=history_idx,
        ) or _last_run_result_content(
            database_path,
            tokens,
            workflow_uuid=workflow.uuid,
            workflow_history_idx=history_idx,
        )
        if content:
            write_workflow_history_result(
                workflow.uuid,
                history_idx,
                userid=userid,
                content=content,
            )
    except Exception:
        logger.exception("failed to write workflow_history result uuid=%s", workflow.uuid)


def _finish_workflow_with_history(
    database_path: Path | str,
    *,
    workflow: WorkflowRecord,
    tokens: list[FlowToken],
    success: bool,
    requester: User | None,
    workflow_history_idx: int = 0,
    user_idx: int | None = None,
) -> WorkflowRecord | None:
    """Mark workflow finished and close the run's ``workflow_history`` row.

    No-op when the run was already closed (force/node stop): the stop's end
    stamp and failure must not be overwritten by a runner finishing late.
    """
    history_idx = int(workflow_history_idx or 0)
    if history_idx > 0 and _is_run_cancelled(database_path, workflow.uuid, history_idx):
        logger.info(
            "workflow finish skipped: run already closed uuid=%s history=%s",
            workflow.uuid,
            history_idx,
        )
        return get_workflow_by_uuid(database_path, workflow.uuid)
    finished = mark_workflow_run_finished(database_path, workflow.uuid, success=success)
    executor = user_idx
    if executor is None:
        executor = int(requester.idx) if requester is not None else 1
    _record_workflow_history_on_end(
        database_path,
        workflow_uuid=workflow.uuid,
        tokens=tokens,
        success=success,
        workflow_history_idx=int(workflow_history_idx or 0),
        user_idx=int(executor or 1),
    )
    return finished or get_workflow_by_uuid(database_path, workflow.uuid)


async def _execute_from_index(
    *,
    database_path: Path | str,
    agent_runtime: Any,
    workflow: WorkflowRecord,
    tokens: list[FlowToken],
    start_index: int,
    previous_result: str,
    requester: User | None,
    workflow_history_idx: int,
    steps: list[WorkflowRunStep] | None = None,
    mark_hitl_approved: bool = False,
) -> WorkflowRunResult:
    work_names = _work_names_for_tokens(database_path, tokens)
    diagram = _diagram_text(database_path, tokens, work_names)
    steps = list(steps or [])
    previous = previous_result or ""
    index = max(0, int(start_index))
    visited_fail: set[str] = set()
    history_idx = int(workflow_history_idx or 0)
    executor_idx = _executor_user_idx(requester)
    from backend.app.db.prod_mode import PROD_MODE_DEV, normalize_prod_mode

    requester_prod_mode = normalize_prod_mode(
        getattr(requester, "current_prod_mode", PROD_MODE_DEV) if requester else PROD_MODE_DEV
    )

    if mark_hitl_approved:
        steps.append(
            WorkflowRunStep(
                kind="hitl",
                label="승인",
                status="ok",
                detail="승인자가 승인하여 실행을 재개했습니다.",
            )
        )

    while index < len(tokens):
        token = tokens[index]
        if token.kind == "start":
            steps.append(WorkflowRunStep(kind="start", label="시작", status="ok"))
            index += 1
            continue
        # Stop recorded by any pod (force stop / node stop): never start the next step.
        if _is_run_cancelled(database_path, workflow.uuid, history_idx):
            return _stopped_run_result(
                database_path,
                workflow=workflow,
                steps=steps,
                workflow_history_idx=history_idx,
            )
        if token.kind == "end":
            steps.append(WorkflowRunStep(kind="end", label="종료", status="ok"))
            finished = _finish_workflow_with_history(
                database_path,
                workflow=workflow,
                tokens=tokens,
                success=True,
                requester=requester,
                workflow_history_idx=history_idx,
            )
            return WorkflowRunResult(
                status="success",
                message="작업 워크플로우가 성공적으로 완료되었습니다.",
                workflow=finished or get_workflow_by_uuid(database_path, workflow.uuid),
                steps=steps,
            )
        hitl_info = _hitl_info_for_token(database_path, token)
        if hitl_info is not None:
            userid, hitl_work_uuid = hitl_info
            if requester is None:
                raise ValueError("승인 요청을 생성하려면 요청자 정보가 필요합니다.")
            steps.append(
                WorkflowRunStep(
                    kind="hitl",
                    label=f"승인:{userid}",
                    status="awaiting",
                    detail="승인 요청을 생성했습니다.",
                    work_uuid=hitl_work_uuid,
                )
            )
            try:
                job_idx = await _notify_hitl_approval(
                    database_path=database_path,
                    workflow=workflow,
                    requester=requester,
                    approver_userid=userid,
                    diagram=diagram,
                    previous_result=previous,
                    resume_index=index + 1,
                    workflow_history_idx=history_idx,
                    hitl_work_uuid=hitl_work_uuid,
                )
            except WorkflowStopRequested:
                return _stopped_run_result(
                    database_path,
                    workflow=workflow,
                    steps=steps,
                    workflow_history_idx=history_idx,
                )
            current = get_workflow_by_uuid(database_path, workflow.uuid)
            return WorkflowRunResult(
                status="awaiting_approval",
                message=f"승인자({userid})에게 승인 요청을 보냈습니다.",
                workflow=current,
                steps=steps,
                job_idx=job_idx,
            )

        if token.kind != "work" or not token.work_uuid:
            raise ValueError(f"지원하지 않는 토큰입니다: {token.raw}")

        node = get_work_node_by_uuid(database_path, token.work_uuid)
        if node is None:
            reason = f"작업노드를 찾을 수 없습니다: {token.work_uuid}"
            steps.append(
                WorkflowRunStep(
                    kind="work",
                    label=token.work_uuid,
                    status="failed",
                    detail=reason,
                    work_uuid=token.work_uuid,
                )
            )
            finished = _finish_workflow_with_history(
                database_path,
                workflow=workflow,
                tokens=tokens,
                success=False,
                requester=requester,
                workflow_history_idx=history_idx,
            )
            return WorkflowRunResult(
                status="failed",
                message=reason,
                workflow=finished,
                steps=steps,
            )

        started_node = mark_work_node_run_started(database_path, node.uuid)
        node_history_idx = _start_work_node_history(
            database_path,
            node,
            workflow_history_idx=history_idx,
            start_date=(
                started_node.last_start_date
                if started_node is not None
                else now_job_datetime()
            ),
            user_idx=executor_idx,
        )
        try:
            await _await_work_node_schedule_if_needed(
                database_path,
                node,
                workflow_uuid=workflow.uuid,
                workflow_history_idx=history_idx,
            )
            attachment_text = _attachment_context_from_previous_hitl(
                database_path, tokens, index
            )
            message = _build_agent_message(
                node, previous, attachment_text=attachment_text
            )
            content = await _invoke_work_node(
                database_path=database_path,
                agent_runtime=agent_runtime,
                node=node,
                message=message,
                workflow_uuid=workflow.uuid,
                is_prod=requester_prod_mode,
                workflow_history_idx=history_idx,
            )
            _assert_structured_work_success(node.script_type, content)
            display_content = _format_structured_work_result(node.script_type, content)
            finished_node = mark_work_node_run_finished(database_path, node.uuid, success=True)
            stamp = (
                finished_node.last_end_date
                if finished_node is not None
                else now_job_datetime()
            )
            _close_work_node_history(
                database_path, node_history_idx, end_date=stamp, success=True
            )
            _store_work_node_run_result(
                database_path,
                node,
                workflow_uuid=workflow.uuid,
                workflow_history_idx=history_idx,
                work_node_history_idx=node_history_idx,
                content=display_content,
            )
            await _maybe_send_work_report_email(
                database_path, node=node, result_content=display_content
            )
            previous = display_content
            steps.append(
                WorkflowRunStep(
                    kind="work",
                    label=node.work_name,
                    status="ok",
                    detail="수행 완료",
                    work_uuid=node.uuid,
                )
            )
            index += 1
            continue
        except WorkflowStopRequested:
            return _finalize_user_stop(
                database_path,
                workflow=workflow,
                tokens=tokens,
                node=node,
                steps=steps,
                requester=requester,
                workflow_history_idx=history_idx,
                work_node_history_idx=node_history_idx,
            )
        except Exception as exc:
            reason = str(exc)[:200]
            _mark_work_node_failed(
                database_path,
                node,
                fail_reason=reason,
                workflow_uuid=workflow.uuid,
                output_message=reason,
            )
            _close_work_node_history(
                database_path,
                node_history_idx,
                end_date=now_job_datetime(),
                success=False,
            )
            _store_work_node_run_result(
                database_path,
                node,
                workflow_uuid=workflow.uuid,
                workflow_history_idx=history_idx,
                work_node_history_idx=node_history_idx,
                content=reason,
            )
            steps.append(
                WorkflowRunStep(
                    kind="work",
                    label=node.work_name,
                    status="failed",
                    detail=reason,
                    work_uuid=node.uuid,
                )
            )
            if token.fail_work_uuid and _is_run_cancelled(
                database_path, workflow.uuid, history_idx
            ):
                return _stopped_run_result(
                    database_path,
                    workflow=workflow,
                    steps=steps,
                    workflow_history_idx=history_idx,
                )
            if token.fail_work_uuid and token.fail_work_uuid not in visited_fail:
                visited_fail.add(token.fail_work_uuid)
                fail_node = get_work_node_by_uuid(database_path, token.fail_work_uuid)
                if fail_node is None:
                    finished = _finish_workflow_with_history(
                        database_path,
                        workflow=workflow,
                        tokens=tokens,
                        success=False,
                        requester=requester,
                        workflow_history_idx=history_idx,
                    )
                    return WorkflowRunResult(
                        status="failed",
                        message=f"실패 분기 작업노드를 찾을 수 없습니다: {token.fail_work_uuid}",
                        workflow=finished,
                        steps=steps,
                    )
                started_fail = mark_work_node_run_started(database_path, fail_node.uuid)
                fail_history_idx = _start_work_node_history(
                    database_path,
                    fail_node,
                    workflow_history_idx=history_idx,
                    start_date=(
                        started_fail.last_start_date
                        if started_fail is not None
                        else now_job_datetime()
                    ),
                    user_idx=executor_idx,
                )
                try:
                    await _await_work_node_schedule_if_needed(
                        database_path,
                        fail_node,
                        workflow_uuid=workflow.uuid,
                        workflow_history_idx=history_idx,
                    )
                    fail_message = _build_agent_message(
                        fail_node,
                        previous,
                        attachment_text=_attachment_context_from_previous_hitl(
                            database_path, tokens, index
                        ),
                    )
                    fail_content = await _invoke_work_node(
                        database_path=database_path,
                        agent_runtime=agent_runtime,
                        node=fail_node,
                        message=fail_message,
                        workflow_uuid=workflow.uuid,
                        is_prod=requester_prod_mode,
                        workflow_history_idx=history_idx,
                    )
                    _assert_structured_work_success(fail_node.script_type, fail_content)
                    fail_display = _format_structured_work_result(
                        fail_node.script_type, fail_content
                    )
                    finished_fail = mark_work_node_run_finished(
                        database_path, fail_node.uuid, success=True
                    )
                    stamp = (
                        finished_fail.last_end_date
                        if finished_fail is not None
                        else now_job_datetime()
                    )
                    _close_work_node_history(
                        database_path, fail_history_idx, end_date=stamp, success=True
                    )
                    _store_work_node_run_result(
                        database_path,
                        fail_node,
                        workflow_uuid=workflow.uuid,
                        workflow_history_idx=history_idx,
                        work_node_history_idx=fail_history_idx,
                        content=fail_display,
                    )
                    await _maybe_send_work_report_email(
                        database_path, node=fail_node, result_content=fail_display
                    )
                    previous = fail_display
                    steps.append(
                        WorkflowRunStep(
                            kind="work",
                            label=fail_node.work_name,
                            status="ok",
                            detail="실패 분기 수행 완료",
                            work_uuid=fail_node.uuid,
                        )
                    )
                    index += 1
                    continue
                except WorkflowStopRequested:
                    return _finalize_user_stop(
                        database_path,
                        workflow=workflow,
                        tokens=tokens,
                        node=fail_node,
                        steps=steps,
                        requester=requester,
                        workflow_history_idx=history_idx,
                        work_node_history_idx=fail_history_idx,
                    )
                except Exception as fail_exc:
                    fail_reason = str(fail_exc)[:200]
                    _mark_work_node_failed(
                        database_path,
                        fail_node,
                        fail_reason=fail_reason,
                        workflow_uuid=workflow.uuid,
                        output_message=fail_reason,
                    )
                    _close_work_node_history(
                        database_path,
                        fail_history_idx,
                        end_date=now_job_datetime(),
                        success=False,
                    )
                    _store_work_node_run_result(
                        database_path,
                        fail_node,
                        workflow_uuid=workflow.uuid,
                        workflow_history_idx=history_idx,
                        work_node_history_idx=fail_history_idx,
                        content=fail_reason,
                    )
                    steps.append(
                        WorkflowRunStep(
                            kind="work",
                            label=fail_node.work_name,
                            status="failed",
                            detail=fail_reason,
                            work_uuid=fail_node.uuid,
                        )
                    )
                    finished = _finish_workflow_with_history(
                        database_path,
                        workflow=workflow,
                        tokens=tokens,
                        success=False,
                        requester=requester,
                        workflow_history_idx=history_idx,
                    )
                    return WorkflowRunResult(
                        status="failed",
                        message=f"실패 분기 수행 실패: {fail_reason}",
                        workflow=finished,
                        steps=steps,
                    )
            finished = _finish_workflow_with_history(
                database_path,
                workflow=workflow,
                tokens=tokens,
                success=False,
                requester=requester,
                workflow_history_idx=history_idx,
            )
            return WorkflowRunResult(
                status="failed",
                message=reason,
                workflow=finished,
                steps=steps,
            )

    finished = _finish_workflow_with_history(
        database_path,
        workflow=workflow,
        tokens=tokens,
        success=False,
        requester=requester,
        workflow_history_idx=history_idx,
    )
    return WorkflowRunResult(
        status="failed",
        message="작업 워크플로우가 종료 토큰 없이 중단되었습니다.",
        workflow=finished,
        steps=steps,
    )


async def run_workflow(
    *,
    database_path: Path | str,
    agent_runtime: Any,
    workflow_uuid: str,
    requester: User,
) -> WorkflowRunResult:
    workflow = get_workflow_by_uuid(database_path, workflow_uuid)
    if workflow is None:
        raise ValueError("작업 워크플로우를 찾을 수 없습니다.")

    tokens = parse_workflow_document(workflow.workflow)
    if not tokens:
        raise ValueError("작업 워크플로우 표현식이 비어 있습니다.")
    if tokens[0].kind != "start" or tokens[-1].kind != "end":
        raise ValueError("작업 워크플로우는 S로 시작하고 E로 끝나야 합니다.")

    started = mark_workflow_run_started(database_path, workflow.uuid)
    if started is None:
        raise ValueError("작업 워크플로우 실행 시작 기록에 실패했습니다.")
    clear_work_node_stop(workflow.uuid)

    history = insert_workflow_history(
        database_path,
        workflow_uuid=started.uuid,
        start_date=started.last_start_date,
        end_date="",
        success=False,
        user_idx=_executor_user_idx(requester),
    )

    return await _execute_from_index(
        database_path=database_path,
        agent_runtime=agent_runtime,
        workflow=started,
        tokens=tokens,
        start_index=0,
        previous_result="",
        requester=requester,
        workflow_history_idx=history.idx,
    )


async def resume_workflow_after_approval(
    *,
    database_path: Path | str,
    agent_runtime: Any,
    job: JobRecord,
) -> WorkflowRunResult | None:
    """Continue from the token after HITL when a workflow approval job is approved.

    Next token may be another work node, another HITL, or End (success).
    """
    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return None
    parsed = parse_workflow_job_message_id(job.message_id)
    if parsed is None:
        logger.warning("workflow job missing resume cursor job=%s message_id=%s", job.idx, job.message_id)
        return None
    workflow_uuid = parsed.workflow_uuid
    resume_index = parsed.resume_index
    workflow = get_workflow_by_uuid(database_path, workflow_uuid)
    if workflow is None:
        raise ValueError(f"승인 재개 대상 작업 워크플로우를 찾을 수 없습니다: {workflow_uuid}")
    tokens = parse_workflow_document(workflow.workflow)
    if not tokens:
        raise ValueError("작업 워크플로우 표현식이 비어 있습니다.")
    if resume_index < 0 or resume_index >= len(tokens):
        raise ValueError(f"승인 재개 위치가 올바르지 않습니다: {resume_index}")
    if not _is_workflow_run_in_progress(workflow):
        # Force-stopped (or otherwise finished) while awaiting approval: never
        # reopen a closed run from a stale approval.
        raise ValueError("이미 종료된 작업 워크플로우 실행은 재개할 수 없습니다.")

    requester = get_user_by_idx(database_path, int(job.requester_idx))
    history_idx = _open_workflow_history_idx(database_path, workflow.uuid)
    if history_idx <= 0:
        history = insert_workflow_history(
            database_path,
            workflow_uuid=workflow.uuid,
            start_date=(workflow.last_start_date or "").strip() or now_job_datetime(),
            end_date="",
            success=False,
            user_idx=_executor_user_idx(requester),
        )
        history_idx = int(history.idx)
    _close_pending_work_node_history(
        database_path, parsed.work_node_history_idx or 0, success=True
    )
    previous = _previous_result_before_index(
        database_path,
        tokens,
        resume_index,
        workflow_uuid=workflow.uuid,
        workflow_history_idx=history_idx,
    )
    return await _execute_from_index(
        database_path=database_path,
        agent_runtime=agent_runtime,
        workflow=workflow,
        tokens=tokens,
        start_index=resume_index,
        previous_result=previous,
        requester=requester,
        workflow_history_idx=history_idx,
        mark_hitl_approved=True,
    )


def fail_workflow_after_rejection(database_path: Path | str, job: JobRecord) -> WorkflowRecord | None:
    """Mark workflow run as failed when HITL approval is rejected."""
    if int(job.job_type) != JOB_TYPE_WORKFLOW:
        return None
    parsed = parse_workflow_job_message_id(job.message_id)
    if parsed is None:
        return None
    workflow_uuid = parsed.workflow_uuid
    clear_work_node_stop(workflow_uuid)
    workflow = get_workflow_by_uuid(database_path, workflow_uuid)
    if workflow is None:
        return None
    if not _is_workflow_run_in_progress(workflow):
        return workflow  # already closed (e.g. force stop) — keep its end stamp
    tokens = parse_workflow_document(workflow.workflow)
    history_idx = _open_workflow_history_idx(database_path, workflow.uuid)
    _close_pending_work_node_history(
        database_path, parsed.work_node_history_idx or 0, success=False
    )
    return _finish_workflow_with_history(
        database_path,
        workflow=workflow,
        tokens=tokens,
        success=False,
        requester=None,
        workflow_history_idx=history_idx,
        user_idx=int(getattr(workflow, "owner", 1) or 1),
    )


def _is_work_node_run_in_progress(node: WorkNodeRecord) -> bool:
    start = (node.last_start_date or "").strip()
    end = (node.last_end_date or "").strip()
    if not start:
        return False
    if not end:
        return True
    return start > end


def stop_running_work_node(
    database_path: Path | str,
    *,
    workflow_uuid: str,
    work_uuid: str,
) -> WorkflowRecord:
    """Request stop of a running work node and mark workflow failed.

    The active runner cooperatively cancels the agent invoke / schedule wait
    and finalizes. This call also updates DB immediately so the UI unlocks.
    """
    workflow = get_workflow_by_uuid(database_path, workflow_uuid)
    if workflow is None:
        raise ValueError("작업 워크플로우를 찾을 수 없습니다.")
    wf_start = (workflow.last_start_date or "").strip()
    wf_end = (workflow.last_end_date or "").strip()
    if not wf_start or (wf_end and wf_start <= wf_end):
        raise ValueError("실행 중인 작업 워크플로우가 아닙니다.")

    node = get_work_node_by_uuid(database_path, work_uuid)
    if node is None:
        raise ValueError("작업노드를 찾을 수 없습니다.")
    referenced = {u.lower() for u in work_uuids_from_expression(workflow.workflow)}
    if node.uuid.lower() not in referenced:
        raise ValueError("이 작업 워크플로우에 속하지 않는 작업노드입니다.")
    if not _is_work_node_run_in_progress(node):
        raise ValueError("실행 중인 작업노드가 아닙니다.")

    request_work_node_stop(workflow.uuid, node.uuid)
    _mark_work_node_failed(
        database_path,
        node,
        fail_reason=USER_STOP_REASON,
        workflow_uuid=workflow.uuid,
        output_message=USER_STOP_REASON,
    )
    history_idx = _open_workflow_history_idx(database_path, workflow.uuid)
    _close_open_work_node_history_for_node(
        database_path,
        work_uuid=node.uuid,
        workflow_history_idx=history_idx,
        success=False,
    )
    finished = mark_workflow_run_finished(database_path, workflow.uuid, success=False)
    if finished is None:
        raise ValueError("작업 워크플로우 종료 기록에 실패했습니다.")
    tokens = parse_workflow_document(workflow.workflow)
    _record_workflow_history_on_end(
        database_path,
        workflow_uuid=workflow.uuid,
        tokens=tokens,
        success=False,
        workflow_history_idx=history_idx,
        user_idx=int(getattr(workflow, "owner", 1) or 1),
    )
    return finished or get_workflow_by_uuid(database_path, workflow.uuid)


def _is_workflow_run_in_progress(record: WorkflowRecord) -> bool:
    start = (record.last_start_date or "").strip()
    end = (record.last_end_date or "").strip()
    if not start:
        return False
    if not end:
        return True
    return start > end


@dataclass
class WorkflowForceStopResult:
    workflow: WorkflowRecord
    outcome: WorkflowForceStopOutcome


def force_stop_workflow(
    database_path: Path | str,
    *,
    workflow_uuid: str,
) -> WorkflowForceStopResult:
    """Force-stop a running workflow whatever state it is in.

    Covers a node executing (any pod), a schedule wait, an approval wait (no
    runner at all) and an orphaned run left by a restarted pod. All DB rows are
    closed in one transaction (:func:`force_stop_workflow_run`); a live runner
    notices the closed ``workflow_history`` row at its next checkpoint, cancels
    the agent invoke and stops without overwriting the stop record.
    """
    outcome = force_stop_workflow_run(
        database_path, workflow_uuid, fail_reason=FORCE_STOP_REASON
    )
    # Same-process runner reacts within 0.5s instead of the DB poll interval.
    for work_uuid in outcome.stopped_work_uuids:
        try:
            request_work_node_stop(outcome.workflow_uuid, work_uuid)
        except ValueError:
            pass

    workflow = get_workflow_by_uuid(database_path, outcome.workflow_uuid)
    if workflow is None:
        raise ValueError("작업 워크플로우를 찾을 수 없습니다.")

    # Best-effort side records (files / agent logs); DB state is already final.
    for work_uuid in outcome.stopped_work_uuids:
        node = get_work_node_by_uuid(database_path, work_uuid)
        if node is None:
            continue
        _safe_log_work_node(
            database_path,
            node,
            output_message=FORCE_STOP_REASON,
            workflow_uuid=workflow.uuid,
            event="force_stopped",
            fail_reason=FORCE_STOP_REASON,
            status="failed",
        )
    tokens = parse_workflow_document(workflow.workflow)
    for history_idx, executor_idx in zip(
        outcome.workflow_history_idxs, outcome.workflow_history_user_idxs
    ):
        _snapshot_workflow_history_result(
            database_path,
            workflow=workflow,
            tokens=tokens,
            workflow_history_idx=history_idx,
            user_idx=executor_idx,
        )
    logger.info(
        "workflow force stopped uuid=%s histories=%s node_histories=%s nodes=%s jobs=%s",
        workflow.uuid,
        list(outcome.workflow_history_idxs),
        list(outcome.work_node_history_idxs),
        list(outcome.stopped_work_uuids),
        list(outcome.cancelled_job_idxs),
    )
    return WorkflowForceStopResult(workflow=workflow, outcome=outcome)
