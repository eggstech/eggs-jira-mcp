from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .agenda import SuggestedAction
from .calendar import WorkCalendar
from .config import EggsConfig
from .gateway import JiraError, JiraGateway
from .identity import Identity
from .mapping import issue_fields_for_write, issue_from_json, qc_owner_history
from .model import Issue


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str
    changes: list[str]
    next_actions: list[str]
    next: Any = None
    code: str | None = None
    missing: list[str] | None = None
    actions: list[SuggestedAction] | None = None


@dataclass(frozen=True)
class EndDayEntry:
    key: str
    time_spent: str
    note: str
    move_to: Literal["ready_for_qc", "done"] | None = None


def clip(text: str, limit: int = 250) -> tuple[str, bool]:
    """Cut text to ``limit`` chars (plus an ellipsis); say whether it was cut."""
    if len(text) <= limit:
        return text, False
    return text[:limit] + "…", True


def _schedule_action(key: str) -> SuggestedAction:
    return SuggestedAction(
        tool="eggs_schedule",
        args={"key": key},
        missing=["start", "end", "estimate"],
    )


def _reschedule_action(key: str) -> SuggestedAction:
    return SuggestedAction(
        tool="eggs_request_reschedule",
        args={"key": key},
        missing=["proposed_end", "reason"],
    )


def _qc_start_action(key: str) -> SuggestedAction:
    return SuggestedAction(tool="eggs_qc_start", args={"key": key}, missing=[])


def _story_gap_actions(key: str, missing: list[str]) -> list[SuggestedAction]:
    """Tools that fill the gaps a story step reports (component has no tool)."""
    actions: list[SuggestedAction] = []
    if "dev_task" in missing:
        actions.append(
            SuggestedAction(
                tool="eggs_create_issue",
                args={
                    "project": key.split("-")[0],
                    "parent": key,
                    "issue_type": "dev_task",
                },
                missing=["summary", "estimate", "part", "assignee"],
            )
        )
    if "qc_owner" in missing:
        actions.append(
            SuggestedAction(tool="eggs_sync_qc_owner", args={"key": key}, missing=[])
        )
    if "due_date" in missing:
        actions.append(
            SuggestedAction(
                tool="eggs_flow_reschedule",
                args={"story_key": key},
                missing=["new_due", "reason"],
            )
        )
    return actions


def _next_ba_step(fitting: str) -> str:
    """Sentence telling the BA which story step fits the current status."""
    if not fitting:
        return "không có bước BA nào áp dụng ở trạng thái này."
    return f"bước tiếp là {fitting}."


def _build_bug_sub_summary(parent: Issue, text: str) -> str:
    if parent.type == "story":
        code = parent.actor_code or "FLOW"
    else:
        code = parent.actor_code or "BUG"
    return f"[{code}][BUG] {text.strip()}"


class Actions:
    """Domain write actions for eggs toolset."""

    def __init__(
        self,
        gateway: Any,
        cfg: EggsConfig,
        cal: WorkCalendar,
        today_fn: Callable[[], date] | None = None,
        bot_gateway: Any = None,
    ) -> None:
        self.gateway = gateway
        self.cfg = cfg
        self.cal = cal
        self.today_fn = today_fn or (
            lambda: datetime.now(ZoneInfo(cfg.timezone)).date()
        )
        self.bot_gateway = bot_gateway

    def _today(self) -> date:
        return self.today_fn()

    def _parse_worklog_started(
        self, started: str | datetime | None
    ) -> tuple[datetime | None, ActionResult | None]:
        """Parse a worklog start: a date (logged at 09:00 local) or a datetime.

        Today's bare date returns None so Jira uses the current time.
        """
        if started is None or (isinstance(started, str) and not started.strip()):
            return None, None
        tz = ZoneInfo(self.cfg.timezone)
        bad = ActionResult(
            ok=False,
            message=(
                f"Thời điểm bắt đầu không hợp lệ: {started}. "
                "Dùng YYYY-MM-DD hoặc YYYY-MM-DDTHH:MM."
            ),
            changes=[],
            next_actions=[],
        )
        if isinstance(started, datetime):
            dt = started
        else:
            text = started.strip()
            try:
                if len(text) == 10:
                    d = date.fromisoformat(text)
                    if d == self._today():
                        return None, None
                    dt = datetime(d.year, d.month, d.day, 9, 0, tzinfo=tz)
                else:
                    dt = datetime.fromisoformat(text)
            except ValueError:
                return None, bad
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        if dt.astimezone(tz).date() > self._today():
            return None, ActionResult(
                ok=False,
                message=f"Không log giờ cho ngày trong tương lai ({started}).",
                changes=[],
                next_actions=[],
            )
        return dt, None

    def _get_raw_and_issue(self, key: str) -> tuple[dict, Issue]:
        raw = self.gateway.get_issue(key)
        return raw, issue_from_json(raw, self.cfg)

    def _get_issue(self, key: str) -> Issue:
        _, issue = self._get_raw_and_issue(key)
        return issue

    def _find_transition(
        self, key: str, logical_trans_name: str
    ) -> tuple[str | None, list[str]]:
        default_names = {
            "analysis_done": "Analysis Done",
            "reopen_analysis": "Reopen Analysis",
            "ready_for_dev": "Ready For Dev",
            "close_epic": "Close Epic",
        }
        target_name = self.cfg.transitions.get(
            logical_trans_name,
            default_names.get(
                logical_trans_name, logical_trans_name.replace("_", " ").title()
            ),
        )
        available = self.gateway.get_transitions(key)
        avail_names = [t["name"] for t in available]
        matched = next(
            (name for name in avail_names if name.lower() == target_name.lower()), None
        )
        return matched, avail_names

    def _unavailable_result(
        self,
        key: str,
        logical_trans_name: str,
        avail_names: list[str],
        actions: list[SuggestedAction] | None = None,
    ) -> ActionResult:
        default_names = {
            "analysis_done": "Analysis Done",
            "reopen_analysis": "Reopen Analysis",
            "ready_for_dev": "Ready For Dev",
            "close_epic": "Close Epic",
        }
        target_name = self.cfg.transitions.get(
            logical_trans_name,
            default_names.get(
                logical_trans_name, logical_trans_name.replace("_", " ").title()
            ),
        )
        avail_str = ", ".join(avail_names) if avail_names else "(không có)"
        return ActionResult(
            ok=False,
            message=(
                f"Transition '{target_name}' không khả dụng cho {key}. "
                f"Các transition hiện có: {avail_str}."
            ),
            changes=[],
            next_actions=[],
            actions=actions or None,
        )

    def _out_of_order_actions(self, issue: Issue) -> list[SuggestedAction]:
        """Next step for a work item whose transition is missing: start or schedule."""
        if issue.baseline_end is None:
            return [_schedule_action(issue.key)]
        if issue.status in ("todo", "open"):
            return [
                SuggestedAction(tool="eggs_start", args={"key": issue.key}, missing=[])
            ]
        return []

    def _do_transition(
        self,
        key: str,
        transition_name: str,
        fields: dict | None = None,
        comment: str | None = None,
    ) -> ActionResult | None:
        try:
            self.gateway.transition(
                key, transition_name, fields=fields, comment=comment
            )
            return None
        except JiraError as e:
            if e.status_code == 400 or e.error_messages or e.errors:
                msgs = list(e.error_messages) + list(e.errors.values())
                msg = (
                    "\n".join(msgs)
                    if msgs
                    else (str(e) or "Lỗi từ Jira (400 Bad Request)")
                )
                return ActionResult(ok=False, message=msg, changes=[], next_actions=[])
            raise

    def _has_open_bug_subtask(self, story_issue: Issue) -> bool:
        subtasks = self.gateway.get_subtasks(story_issue.key)
        for st in subtasks:
            fields = st.get("fields", {})
            type_name = fields.get("issuetype", {}).get("name")
            status_name = fields.get("status", {}).get("name")
            if (
                type_name
                and self.cfg.type_logical(type_name, is_subtask=True) == "bug_sub"
            ):
                if status_name and self.cfg.status_logical(status_name) not in (
                    "done",
                    "cancelled",
                ):
                    return True
        return False

    def _get_open_subtasks_from_list(
        self, subtasks: list[dict]
    ) -> list[tuple[str, str]]:
        open_items: list[tuple[str, str]] = []
        for st in subtasks:
            st_key = st.get("key", "") or str(st.get("id", ""))
            fields = st.get("fields", {})
            status_obj = fields.get("status", {})
            status_name = status_obj.get("name", "")
            logical = self.cfg.status_logical(status_name)
            is_done = logical in ("done", "cancelled")
            status_cat = status_obj.get("statusCategory", {}).get("key")
            if not is_done and status_cat == "done":
                is_done = True
            if not is_done:
                open_items.append((st_key, status_name))
        return open_items

    def _get_open_subtasks_with_status(self, key: str) -> list[tuple[str, str]]:
        subtasks = self.gateway.get_subtasks(key)
        return self._get_open_subtasks_from_list(subtasks)

    def _get_open_subtasks(self, key: str) -> list[str]:
        return [k for k, _ in self._get_open_subtasks_with_status(key)]

    # -------------------------------------------------------------------------
    # Work items
    # -------------------------------------------------------------------------

    def schedule(
        self,
        key: str,
        start: date,
        end: date,
        estimate: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        issue = self._get_issue(key)
        if not issue.is_work_item:
            return ActionResult(
                ok=False,
                message=f"Issue {key} không phải là phần việc (work item).",
                changes=[],
                next_actions=[],
            )
        if issue.baseline_end is not None:
            return ActionResult(
                ok=False,
                message=(
                    f"Issue {key} đã có Baseline, "
                    "hãy xin dời lịch (request_reschedule)."
                ),
                changes=[],
                next_actions=["request_reschedule"],
            )
        if not estimate or not estimate.strip():
            return ActionResult(
                ok=False,
                message="Estimate là bắt buộc và không được để trống.",
                changes=[],
                next_actions=[],
            )
        if end < self._today():
            return ActionResult(
                ok=False,
                message=(
                    f"Planned End ({end}) không được trước ngày hôm nay "
                    f"({self._today()})."
                ),
                changes=[],
                next_actions=[],
                actions=[
                    _schedule_action(key)
                    if issue.baseline_end is None
                    else _reschedule_action(key)
                ],
            )
        if end < start:
            return ActionResult(
                ok=False,
                message=(
                    f"Planned End ({end}) không được trước Planned Start ({start})."
                ),
                changes=[],
                next_actions=[],
            )

        matched, avail = self._find_transition(key, "schedule")
        if not matched:
            return self._unavailable_result(key, "schedule", avail)

        changes = [
            f"Set Planned Start = {start}",
            f"Set Planned End = {end}",
            f"Set Estimate = {estimate.strip()}",
        ]

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ lên lịch cho {key}",
                changes=changes,
                next_actions=["start"],
            )

        payload = issue_fields_for_write(self.cfg, planned_start=start, planned_end=end)
        payload["timetracking"] = {"originalEstimate": estimate.strip()}
        err = self._do_transition(key, matched, fields=payload)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã lên lịch thành công cho {key}.",
            changes=changes,
            next_actions=["start"],
        )

    def start(
        self,
        key: str,
        start: date | None = None,
        end: date | None = None,
        estimate: str | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        issue = self._get_issue(key)
        if not issue.is_work_item:
            return ActionResult(
                ok=False,
                message=f"Issue {key} không phải là phần việc.",
                changes=[],
                next_actions=[],
            )

        dates_passed = (
            start is not None
            or end is not None
            or (estimate is not None and bool(estimate.strip()))
        )

        if dates_passed:
            if issue.baseline_end is not None:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue {key} đã có Baseline, "
                        "hãy xin dời lịch (request_reschedule)."
                    ),
                    changes=[],
                    next_actions=["request_reschedule"],
                    actions=[_reschedule_action(key)],
                )
            if start is None or end is None or not estimate or not estimate.strip():
                return ActionResult(
                    ok=False,
                    message=(
                        "Khi truyền ngày bắt đầu, cần cung cấp đầy đủ "
                        "start, end và estimate."
                    ),
                    changes=[],
                    next_actions=[],
                )
            sched_res = self.schedule(
                key, start=start, end=end, estimate=estimate, dry_run=True
            )
            if not sched_res.ok:
                return sched_res

            matched, avail = self._find_transition(key, "start")
            if not matched:
                return self._unavailable_result(key, "start", avail)

            changes = sched_res.changes + ["Chuyển trạng thái sang Dev In Progress"]
            if dry_run:
                return ActionResult(
                    ok=True,
                    message=f"[Dry-run] Sẽ lên lịch và bắt đầu thực hiện {key}",
                    changes=changes,
                    next_actions=["log_work", "submit_qc", "block"],
                )

            sched_write_res = self.schedule(
                key, start=start, end=end, estimate=estimate, dry_run=False
            )
            if not sched_write_res.ok:
                return sched_write_res

            err = self._do_transition(key, matched)
            if err:
                return err
            return ActionResult(
                ok=True,
                message=f"Đã lên lịch và bắt đầu thực hiện {key}.",
                changes=changes,
                next_actions=["log_work", "submit_qc", "block"],
            )

        if issue.baseline_end is None:
            return ActionResult(
                ok=False,
                message=(
                    f"Không thể bắt đầu: issue {key} chưa có lịch (Baseline End). "
                    "Vui lòng lên lịch trước khi bắt đầu."
                ),
                changes=[],
                next_actions=["schedule"],
                actions=[_schedule_action(key)],
            )

        matched, avail = self._find_transition(key, "start")
        if not matched:
            return self._unavailable_result(key, "start", avail)

        changes = ["Chuyển trạng thái sang Dev In Progress"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ bắt đầu thực hiện {key}",
                changes=changes,
                next_actions=["log_work", "submit_qc", "block"],
            )

        err = self._do_transition(key, matched)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã bắt đầu thực hiện {key}.",
            changes=changes,
            next_actions=["log_work", "submit_qc", "block"],
        )

    def log_work(
        self,
        key: str,
        time_spent: str,
        note: str,
        started: str | datetime | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not time_spent or not time_spent.strip():
            return ActionResult(
                ok=False,
                message="time_spent không được để trống.",
                changes=[],
                next_actions=[],
            )
        started_dt, started_err = self._parse_worklog_started(started)
        if started_err:
            return started_err

        try:
            issue = self._get_issue(key)
        except (JiraError, KeyError, ValueError):
            return ActionResult(
                ok=False,
                message=f"Không tìm thấy issue {key} hoặc bạn không có quyền xem.",
                changes=[],
                next_actions=[],
            )

        if issue.is_resolved:
            return ActionResult(
                ok=False,
                message=f"Issue {key} đã hoàn thành (resolved), không thể log work.",
                changes=[],
                next_actions=[],
            )

        day_str = (
            f" ngày {started_dt.astimezone(ZoneInfo(self.cfg.timezone)):%d/%m}"
            if started_dt is not None
            else ""
        )
        changes = [f"Ghi nhận {time_spent}{day_str}: {note}"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ log {time_spent} cho {key}",
                changes=changes,
                next_actions=[],
            )

        self.gateway.add_worklog(
            key, time_spent=time_spent, comment=note, started=started_dt
        )
        return ActionResult(
            ok=True,
            message=f"Đã log {time_spent} cho {key}.",
            changes=changes,
            next_actions=[],
        )

    def submit_qc(
        self,
        key: str,
        time_spent: str | None = None,
        note: str = "",
        *,
        qc_owner: str | None = None,
        dry_run: bool = False,
    ) -> ActionResult:
        issue = self._get_issue(key)
        if issue.type == "dev_task" and issue.parent_type in ("adhoc", "bug"):
            parent_desc = (
                "Ad-hoc Task" if issue.parent_type == "adhoc" else "Bug stand-alone"
            )
            return ActionResult(
                ok=False,
                message=(
                    f"Dev Task {key} thuộc {parent_desc} không qua QC. "
                    "Vui lòng dùng finish() để hoàn thành."
                ),
                changes=[],
                next_actions=["finish"],
            )

        if issue.type in ("adhoc", "bug"):
            open_subtasks = self._get_open_subtasks(key)
            if open_subtasks:
                sub_list = ", ".join(open_subtasks)
                type_name = (
                    "Ad-hoc Task" if issue.type == "adhoc" else "Bug stand-alone"
                )
                return ActionResult(
                    ok=False,
                    message=(
                        f"{type_name} {key} vẫn còn sub-task chưa hoàn thành "
                        f"({sub_list}). Cần hoàn thành tất cả sub-task trước khi "
                        "Submit QC."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if qc_owner and issue.type not in ("adhoc", "bug"):
            return ActionResult(
                ok=False,
                message=(
                    "QC Owner của Dev Task/Bug con lấy từ Story hoặc Ad-hoc Task cha."
                ),
                changes=[],
                next_actions=[],
            )

        fields: dict[str, Any] | None = None
        effective_qc_owner: str | None = None
        if issue.type in ("adhoc", "bug"):
            effective_qc_owner = qc_owner or issue.qc_owner
            if not effective_qc_owner:
                if issue.type == "bug":
                    message = (
                        f"Bug stand-alone {key} cần có QC Owner để chuyển sang "
                        "QC TO DO. Ai sẽ kiểm thử task này? Vui lòng cung cấp "
                        "qc_owner."
                    )
                    next_acts = ["submit_qc"]
                else:
                    message = (
                        f"Ad-hoc Task {key} cần có QC Owner để chuyển sang "
                        "QC TO DO. Ai sẽ kiểm thử task này? Vui lòng cung cấp "
                        "qc_owner hoặc dùng finish() nếu không cần QC."
                    )
                    next_acts = ["submit_qc", "finish"]
                return ActionResult(
                    ok=False,
                    message=message,
                    changes=[],
                    next_actions=next_acts,
                    code="missing_qc_owner",
                )
            if qc_owner:
                qc_field_id = self.cfg.fields.get("qc_owner")
                if not qc_field_id:
                    return ActionResult(
                        ok=False,
                        message="Thiếu cấu hình fields.qc_owner",
                        changes=[],
                        next_actions=[],
                    )
                fields = {qc_field_id: {"name": qc_owner}}

        matched, avail = self._find_transition(key, "submit_qc")
        if not matched:
            return self._unavailable_result(
                key, "submit_qc", avail, self._out_of_order_actions(issue)
            )

        changes = ["Chuyển trạng thái sang QC TO DO"]
        if issue.type in ("adhoc", "bug") and effective_qc_owner:
            if issue.qc_owner and qc_owner and issue.qc_owner != qc_owner:
                changes.append(f"Đổi QC Owner: {issue.qc_owner} → {qc_owner}")
            else:
                changes.append(f"QC Owner: {effective_qc_owner}")
        if time_spent:
            changes.append(f"Log work {time_spent}: {note}")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ nộp QC cho {key}",
                changes=changes,
                next_actions=["qc_start"],
            )

        if time_spent:
            self.gateway.add_worklog(key, time_spent=time_spent, comment=note)

        err = self._do_transition(key, matched, fields=fields)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã nộp QC thành công cho {key}.",
            changes=changes,
            next_actions=["qc_start"],
        )

    def finish(
        self,
        key: str,
        time_spent: str | None = None,
        note: str = "",
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        issue = self._get_issue(key)
        if issue.type in ("adhoc", "bug"):
            open_subtasks = self._get_open_subtasks(key)
            if open_subtasks:
                sub_list = ", ".join(open_subtasks)
                type_name = (
                    "Ad-hoc Task" if issue.type == "adhoc" else "Bug stand-alone"
                )
                return ActionResult(
                    ok=False,
                    message=(
                        f"{type_name} {key} vẫn còn sub-task chưa hoàn thành "
                        f"({sub_list}). Cần hoàn thành tất cả sub-task trước khi "
                        "hoàn thành."
                    ),
                    changes=[],
                    next_actions=[],
                )

        matched, avail = self._find_transition(key, "finish")
        if not matched:
            return self._unavailable_result(
                key, "finish", avail, self._out_of_order_actions(issue)
            )

        changes = ["Chuyển trạng thái sang Done"]
        if time_spent:
            changes.append(f"Log work {time_spent}: {note}")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ hoàn thành {key}",
                changes=changes,
                next_actions=[],
            )

        if time_spent:
            self.gateway.add_worklog(key, time_spent=time_spent, comment=note)

        err = self._do_transition(
            key, matched, comment=note if (note and not time_spent) else None
        )
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã hoàn thành {key}.",
            changes=changes,
            next_actions=[],
        )

    def block(
        self,
        key: str,
        reason: str,
        blocked_by: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not reason or not reason.strip():
            return ActionResult(
                ok=False,
                message="Lý do block không được để trống.",
                changes=[],
                next_actions=[],
            )
        if not blocked_by or blocked_by not in self.cfg.blocked_by_values:
            allowed_str = ", ".join(f"'{v}'" for v in self.cfg.blocked_by_values)
            return ActionResult(
                ok=False,
                message=(
                    f"blocked_by bắt buộc là một trong các giá trị: {allowed_str}."
                ),
                changes=[],
                next_actions=[],
            )

        self._get_issue(key)
        matched, avail = self._find_transition(key, "block")
        if not matched:
            return self._unavailable_result(key, "block", avail)

        short_reason, reason_cut = clip(reason)
        cut_note = (
            " Lý do dài quá 250 ký tự nên đã rút gọn; toàn văn nằm trong comment."
            if reason_cut
            else ""
        )
        changes = [
            "Chuyển trạng thái Block",
            f"Set Blocked By = {blocked_by}",
            f"Set Block Reason = {short_reason}",
            f'Ghi comment "Block ({blocked_by}): {reason}"',
        ]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ block {key}.{cut_note}",
                changes=changes,
                next_actions=["unblock"],
            )

        payload = issue_fields_for_write(
            self.cfg,
            blocked_by=blocked_by,
            block_reason=short_reason,
        )
        err = self._do_transition(
            key,
            matched,
            fields=payload,
            comment=f"Block ({blocked_by}): {reason}",
        )
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã block {key}.{cut_note}",
            changes=changes,
            next_actions=["unblock"],
        )

    def unblock(
        self,
        key: str,
        note: str = "",
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        self._get_issue(key)
        matched, avail = self._find_transition(key, "unblock")
        if not matched:
            return self._unavailable_result(key, "unblock", avail)

        changes = ["Gỡ Block và xóa cờ Impediment"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ gỡ block {key}",
                changes=changes,
                next_actions=[],
            )

        err = self._do_transition(key, matched, comment=note if note else None)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã gỡ block cho {key}.",
            changes=changes,
            next_actions=[],
        )

    def request_reschedule(
        self,
        key: str,
        new_end: date | None = None,
        reason: str = "",
        interrupted_by: str | None = None,
        *,
        proposed_end: date | None = None,
        no_impact: bool = False,
        note: str = "",
        dry_run: bool = False,
    ) -> ActionResult:
        if no_impact:
            return self.confirm_no_impact(key, note=note or reason, dry_run=dry_run)

        actual_end = proposed_end or new_end
        if actual_end is None:
            return ActionResult(
                ok=False,
                message="Ngày đề xuất (proposed_end/new_end) không được để trống.",
                changes=[],
                next_actions=[],
            )
        if isinstance(actual_end, str):
            try:
                actual_end = date.fromisoformat(actual_end)
            except ValueError:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Định dạng ngày không hợp lệ: {actual_end}. "
                        "Yêu cầu YYYY-MM-DD."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if not reason or not reason.strip():
            return ActionResult(
                ok=False,
                message="Lý do dời lịch không được để trống.",
                changes=[],
                next_actions=[],
            )

        issue = self._get_issue(key)
        if not issue.baseline_end:
            return ActionResult(
                ok=False,
                message="Chưa có Baseline End, không thể yêu cầu dời lịch.",
                changes=[],
                next_actions=[],
            )
        if issue.is_resolved:
            return ActionResult(
                ok=False,
                message="Issue đã hoàn thành (resolved), không thể yêu cầu dời lịch.",
                changes=[],
                next_actions=[],
            )
        if actual_end < self._today():
            return ActionResult(
                ok=False,
                message=f"Không thể dời lịch về ngày trong quá khứ ({actual_end}).",
                changes=[],
                next_actions=[],
            )

        is_interrupt = (
            reason.strip().lower()
            == self.cfg.reschedule_interrupt_value.strip().lower()
        )
        if is_interrupt and not interrupted_by:
            val = self.cfg.reschedule_interrupt_value
            return ActionResult(
                ok=False,
                message=f"Lý do '{val}' bắt buộc phải có interrupted_by.",
                changes=[],
                next_actions=[],
            )

        if interrupted_by:
            try:
                self._get_issue(interrupted_by)
            except (JiraError, KeyError, ValueError) as e:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue chen ngang {interrupted_by} không tồn tại hoặc "
                        f"không thể truy cập: {e}"
                    ),
                    changes=[],
                    next_actions=[],
                )

        matched, avail = self._find_transition(key, "request_reschedule")
        if not matched:
            return self._unavailable_result(key, "request_reschedule", avail)

        changes = [
            f"Yêu cầu dời lịch đến {actual_end}",
            f"Lý do: {reason}",
        ]
        if interrupted_by:
            changes.append(f"Gắn link bị chen ngang bởi: {interrupted_by}")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ yêu cầu dời lịch cho {key}",
                changes=changes,
                next_actions=["decide_reschedule"],
            )

        if interrupted_by:
            self.gateway.link(
                self.cfg.link_types["interrupts"],
                inward_key=interrupted_by,
                outward_key=key,
            )

        payload = issue_fields_for_write(
            self.cfg,
            proposed_end=actual_end,
            reschedule_reason=reason,
        )
        err = self._do_transition(
            key, matched, fields=payload, comment=note if note else None
        )
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã gửi yêu cầu dời lịch cho {key}.",
            changes=changes,
            next_actions=["decide_reschedule"],
        )

    def confirm_no_impact(
        self,
        key: str,
        note: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not note or not note.strip():
            return ActionResult(
                ok=False,
                message=(
                    "Ghi chú xác nhận không ảnh hưởng tiến độ (comment) "
                    "là bắt buộc và không được để trống."
                ),
                changes=[],
                next_actions=[],
            )

        issue = self._get_issue(key)
        current_user = self.gateway.current_user()
        if not issue.assignee or issue.assignee.lower() != current_user.lower():
            return ActionResult(
                ok=False,
                message=(
                    f"Chỉ người được giao việc ({issue.assignee}) "
                    "mới có thể xác nhận không ảnh hưởng."
                ),
                changes=[],
                next_actions=[],
            )
        if "NEED_RESCHEDULE" not in issue.health_flags:
            return ActionResult(
                ok=False,
                message=f"Issue {key} không có cờ cảnh báo NEED_RESCHEDULE.",
                changes=[],
                next_actions=[],
            )
        matched, avail = self._find_transition(key, "confirm_no_impact")
        if not matched:
            return self._unavailable_result(key, "confirm_no_impact", avail)

        changes = ["Xác nhận không ảnh hưởng tiến độ (Confirm No Impact)"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ xác nhận không ảnh hưởng tiến độ cho {key}",
                changes=changes,
                next_actions=[],
            )

        err = self._do_transition(key, matched, comment=note)
        if err:
            return err
        return ActionResult(
            ok=True,
            message=f"Đã xác nhận không ảnh hưởng tiến độ cho {key}.",
            changes=changes,
            next_actions=[],
        )

    def end_day(
        self,
        entries: list[EndDayEntry],
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> ActionResult:
        # 11/11: ending the day early is allowed (people leave early), but the
        # confirmation says so instead of silently accepting it.
        early_warning: str | None = None
        if now is not None:
            local_now = now.astimezone(ZoneInfo(self.cfg.timezone))
            end_hour = self.cfg.thresholds.end_day_hour
            if self.cal.is_working_day(local_now.date()) and local_now.hour < end_hour:
                early_warning = (
                    f"Chưa tới {end_hour}:00 (bây giờ {local_now:%H:%M}): "
                    "bạn kết thúc ngày sớm?"
                )
        # Pre-validate all entries first before executing any writes
        sub_results: list[tuple[str, ActionResult]] = []
        for e in entries:
            if not e.time_spent or not e.time_spent.strip():
                sub_results.append(
                    (
                        e.key,
                        ActionResult(
                            ok=False,
                            message="time_spent không được để trống.",
                            changes=[],
                            next_actions=[],
                        ),
                    )
                )
                continue
            if e.move_to == "ready_for_qc":
                sub_res = self.submit_qc(
                    e.key, time_spent=e.time_spent, note=e.note, dry_run=True
                )
            elif e.move_to == "done":
                sub_res = self.finish(
                    e.key, time_spent=e.time_spent, note=e.note, dry_run=True
                )
            elif e.move_to is None:
                sub_res = self.log_work(
                    e.key, time_spent=e.time_spent, note=e.note, dry_run=True
                )
            else:
                sub_res = ActionResult(
                    ok=False,
                    message=f"move_to không hợp lệ: {e.move_to}",
                    changes=[],
                    next_actions=[],
                )
            sub_results.append((e.key, sub_res))

        missing_qc_types: dict[str, str] = {}
        fatal_failures: list[str] = []

        for k, r in sub_results:
            if not r.ok:
                if r.code == "missing_qc_owner":
                    issue_type = "bug" if "Bug stand-alone" in r.message else "adhoc"
                    missing_qc_types[k] = issue_type
                else:
                    fatal_failures.append(f"{k}: {r.message}")

        if fatal_failures:
            return ActionResult(
                ok=False,
                message="Một số công việc không hợp lệ: " + "; ".join(fatal_failures),
                changes=[],
                next_actions=[],
            )

        def _missing_qc_message(k: str, itype: str) -> str:
            if itype == "bug":
                return (
                    f"Chưa log time cho {k}: Bug stand-alone cần có QC Owner "
                    "để chuyển sang QC TO DO. Ai sẽ kiểm thử task này? "
                    "Vui lòng cung cấp qc_owner."
                )
            return (
                f"Chưa log time cho {k}: Ad-hoc Task cần có QC Owner để chuyển sang "
                "QC TO DO. Ai sẽ kiểm thử task này? Vui lòng cung cấp qc_owner "
                "hoặc dùng finish() nếu không cần QC."
            )

        if dry_run:
            if missing_qc_types:
                dry_results = []
                for _e, (k, r) in zip(entries, sub_results, strict=True):
                    if k in missing_qc_types:
                        dry_results.append(
                            (k, False, _missing_qc_message(k, missing_qc_types[k]))
                        )
                    else:
                        dry_results.append((k, True, r.message))
                per_key_lines = [
                    f"- {k}: {'Thành công' if ok else 'Thất bại'} - {msg}"
                    for k, ok, msg in dry_results
                ]
                return ActionResult(
                    ok=False,
                    message=(
                        "Một số công việc ghi nhận thất bại:\n"
                        + "\n".join(per_key_lines)
                    ),
                    changes=[],
                    next_actions=[],
                )
            changes: list[str] = [early_warning] if early_warning else []
            for e in entries:
                changes.append(f"Log {e.time_spent} trên {e.key}: {e.note}")
                if e.move_to:
                    changes.append(f"Chuyển {e.key} sang {e.move_to}")
            return ActionResult(
                ok=True,
                message="[Dry-run] Sẽ ghi nhận công việc cuối ngày",
                changes=changes,
                next_actions=[],
            )

        write_results: list[tuple[str, bool, str]] = []
        write_changes: list[str] = []
        any_failed = False
        for e in entries:
            if e.key in missing_qc_types:
                any_failed = True
                write_results.append(
                    (e.key, False, _missing_qc_message(e.key, missing_qc_types[e.key]))
                )
                continue
            try:
                if e.move_to == "ready_for_qc":
                    sub_res = self.submit_qc(
                        e.key, time_spent=e.time_spent, note=e.note, dry_run=False
                    )
                elif e.move_to == "done":
                    sub_res = self.finish(
                        e.key, time_spent=e.time_spent, note=e.note, dry_run=False
                    )
                else:
                    sub_res = self.log_work(
                        e.key, time_spent=e.time_spent, note=e.note, dry_run=False
                    )
                write_results.append((e.key, sub_res.ok, sub_res.message))
                if sub_res.ok:
                    write_changes.extend(sub_res.changes)
                else:
                    any_failed = True
            except (JiraError, KeyError, ValueError) as exc:
                any_failed = True
                write_results.append((e.key, False, str(exc)))

        per_key_lines = [
            f"- {k}: {'Thành công' if ok else 'Thất bại'} - {msg}"
            for k, ok, msg in write_results
        ]
        if any_failed:
            err_msg = "Một số công việc ghi nhận thất bại:\n" + "\n".join(per_key_lines)
            return ActionResult(
                ok=False,
                message=err_msg,
                changes=write_changes,
                next_actions=[],
            )

        ok_msg = "Đã ghi nhận công việc cuối ngày thành công:\n" + "\n".join(
            per_key_lines
        )
        return ActionResult(
            ok=True,
            message=ok_msg,
            changes=write_changes,
            next_actions=[],
        )

    # -------------------------------------------------------------------------
    # QC
    # -------------------------------------------------------------------------

    def qc_start(self, key: str, *, dry_run: bool = False) -> ActionResult:
        self._get_issue(key)
        matched, avail = self._find_transition(key, "start_test")
        if not matched:
            return self._unavailable_result(key, "start_test", avail)

        changes = ["Chuyển trạng thái sang Test In Progress"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ bắt đầu kiểm thử {key}",
                changes=changes,
                next_actions=["qc_pass", "qc_fail"],
            )

        err = self._do_transition(key, matched)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã bắt đầu kiểm thử {key}.",
            changes=changes,
            next_actions=["qc_pass", "qc_fail"],
        )

    def qc_pass(
        self,
        key: str,
        time_spent: str | None = None,
        note: str = "",
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        raw, issue = self._get_raw_and_issue(key)
        if issue.status in ("done", "cancelled"):
            status_display = self.cfg.statuses.get(issue.status, issue.status.title())
            return ActionResult(
                ok=False,
                message=f"{key} đã {status_display} rồi.",
                changes=[],
                next_actions=[],
            )
        if issue.status != "testing":
            status_display = self.cfg.statuses.get(issue.status, issue.status.title())
            return ActionResult(
                ok=False,
                message=(
                    f"{key} chưa tới bước test (đang {status_display}); "
                    + (
                        "QC cần bắt đầu test trước (eggs_qc_start)."
                        if issue.status == "ready_for_qc"
                        else "Dev cần Submit QC trước."
                    )
                ),
                changes=[],
                next_actions=[],
                actions=(
                    [_qc_start_action(key)] if issue.status == "ready_for_qc" else None
                ),
            )

        if not note or not note.strip():
            return ActionResult(
                ok=False,
                message="Comment (ghi chú) bắt buộc cho QC Pass.",
                changes=[],
                next_actions=[],
            )

        if issue.type in ("story", "adhoc"):
            subtasks = raw.get("fields", {}).get("subtasks")
            if subtasks is None and issue.type == "adhoc":
                subtasks = self.gateway.get_subtasks(key)
            elif subtasks is None:
                subtasks = []
            open_subs = self._get_open_subtasks_from_list(subtasks)
            if open_subs:
                items_str = ", ".join(f"{k} ({s})" for k, s in open_subs)
                return ActionResult(
                    ok=False,
                    message=(
                        f"{key} còn bug chưa xong: {items_str}. "
                        "QC Pass được khi mọi sub-task Done/Cancelled."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if issue.type == "story" and not time_spent:
            caller = self.gateway.current_user()
            raw2 = self.gateway.get_issue(key)
            worklog_field = raw2.get("fields", {}).get("worklog", {})
            raw_worklogs = worklog_field.get("worklogs", [])
            total_worklogs = worklog_field.get("total", len(raw_worklogs))
            if total_worklogs > len(raw_worklogs):
                raw_worklogs = self.gateway.get_worklogs(key)

            has_worklog = any(
                wl.get("author", {}).get("name", "").lower() == caller.lower()
                for wl in raw_worklogs
            )
            if not has_worklog:
                return ActionResult(
                    ok=False,
                    message=(
                        f"QC Pass cho Story ({key}) yêu cầu người thực hiện ({caller}) "
                        "phải có worklog trên Story. Vui lòng cung cấp time_spent."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if issue.type == "bug":
            open_subtasks = self._get_open_subtasks(key)
            if open_subtasks:
                sub_list = ", ".join(open_subtasks)
                return ActionResult(
                    ok=False,
                    message=(
                        f"Bug stand-alone {key} vẫn còn sub-task chưa hoàn thành "
                        f"({sub_list}). Cần hoàn thành tất cả sub-task trước khi "
                        "QC Pass."
                    ),
                    changes=[],
                    next_actions=[],
                )

        matched, avail = self._find_transition(key, "qc_pass")
        if not matched:
            return self._unavailable_result(key, "qc_pass", avail)

        changes = ["Xác nhận QC Pass"]
        if time_spent:
            changes.append(f"Log work {time_spent}: {note}")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ xác nhận QC Pass cho {key}",
                changes=changes,
                next_actions=[],
            )

        if time_spent:
            self.gateway.add_worklog(key, time_spent, comment=note)

        err = self._do_transition(key, matched, comment=note)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã xác nhận QC Pass cho {key}.",
            changes=changes,
            next_actions=[],
        )

    def qc_fail(
        self,
        key: str,
        time_spent: str | None = None,
        reason: str = "",
        bugs: list[str] | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not reason or not reason.strip():
            return ActionResult(
                ok=False,
                message="Lý do QC Fail (comment) bắt buộc và không được để trống.",
                changes=[],
                next_actions=[],
            )

        issue = self._get_issue(key)
        actual_bugs = bugs or []
        if issue.type == "story":
            if not actual_bugs and not self._has_open_bug_subtask(issue):
                return ActionResult(
                    ok=False,
                    message=(
                        f"QC Fail cho Story ({key}) bắt buộc phải có ít nhất 1 "
                        "Bug sub-task đang mở (hãy truyền bugs hoặc tạo Bug "
                        "sub-task trước)."
                    ),
                    changes=[],
                    next_actions=[],
                )
            target_story_key = issue.key
            parent_for_bugs = issue
        elif issue.type == "adhoc":
            target_story_key = issue.key
            parent_for_bugs = issue
        elif issue.type == "bug":
            if actual_bugs:
                return ActionResult(
                    ok=False,
                    message=(
                        "Bug stand-alone không có Bug con: chưa đạt thì QC Fail "
                        "để trả về Dev; lỗi khác thì tạo Bug stand-alone mới "
                        f'bằng eggs_create_issue(issue_type="bug", '
                        f'related_to="{key}").'
                    ),
                    changes=[],
                    next_actions=[],
                )
            target_story_key = issue.key
            parent_for_bugs = issue
        else:
            if not issue.parent_key:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Không thể QC Fail: phần việc {key} không thuộc một Story "
                        "hoặc Ad-hoc Task."
                    ),
                    changes=[],
                    next_actions=[],
                )
            parent = self._get_issue(issue.parent_key)
            if parent.type == "bug":
                if actual_bugs:
                    return ActionResult(
                        ok=False,
                        message=(
                            "Bug stand-alone không có Bug con: chưa đạt thì QC Fail "
                            "để trả về Dev; lỗi khác thì tạo Bug stand-alone mới "
                            f'bằng eggs_create_issue(issue_type="bug", '
                            f'related_to="{parent.key}").'
                        ),
                        changes=[],
                        next_actions=[],
                    )
                return ActionResult(
                    ok=False,
                    message=(
                        f"Không thể QC Fail: phần việc {key} thuộc Bug stand-alone "
                        "không qua QC riêng."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if parent.type == "adhoc":
                if issue.type != "bug_sub":
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Không thể QC Fail: phần việc {key} không thuộc Story "
                            "(thuộc Ad-hoc Task nhưng chỉ Bug sub-task mới qua "
                            "QC riêng)."
                        ),
                        changes=[],
                        next_actions=[],
                    )
            elif parent.type != "story":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Không thể QC Fail: phần việc {key} không thuộc một Story."
                    ),
                    changes=[],
                    next_actions=[],
                )
            target_story_key = issue.parent_key
            parent_for_bugs = parent

        matched, avail = self._find_transition(key, "qc_fail")
        if not matched:
            return self._unavailable_result(
                key,
                "qc_fail",
                avail,
                [_qc_start_action(key)] if issue.status == "ready_for_qc" else None,
            )

        changes = [f"Chuyển trạng thái QC Fail: {reason}"]
        for b in actual_bugs:
            changes.append(f"Tạo Bug sub-task: {b}")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ báo QC Fail cho {key}",
                changes=changes,
                next_actions=[],
            )

        bug_type_name = self.cfg.issue_types["bug_sub"][0]
        created_bugs: list[str] = []
        for b in actual_bugs:
            summary = _build_bug_sub_summary(parent_for_bugs, b)
            create_payload = {
                "project": {"key": issue.project},
                "issuetype": {"name": bug_type_name},
                "summary": summary,
                "parent": {"key": target_story_key},
            }
            new_key = self.gateway.create_issue(create_payload)
            created_bugs.append(new_key)

        if time_spent:
            self.gateway.add_worklog(key, time_spent, comment=reason)

        try:
            err = self._do_transition(key, matched, comment=reason)
        except JiraError as exc:
            # Intentionally catch all JiraErrors (e.g. non-400) so transition errors
            # return ok=False on every path instead of raising.
            err = ActionResult(
                ok=False,
                message=str(exc) or "Lỗi từ Jira",
                changes=[],
                next_actions=[],
            )

        if err:
            notes: list[str] = []
            if time_spent:
                notes.append(f"Đã log {time_spent} trên {key}.")
            if created_bugs:
                bug_list = ", ".join(created_bugs)
                notes.append(
                    f"Các Bug sub-task sau đã được tạo: {bug_list}. "
                    "Bạn có thể huỷ hoặc tái sử dụng chúng."
                )
            if notes:
                note_str = " ".join(notes)
                return ActionResult(
                    ok=False,
                    message=f"{err.message}\nLưu ý: {note_str}",
                    changes=err.changes,
                    next_actions=err.next_actions,
                )
            return err

        return ActionResult(
            ok=True,
            message=f"Đã báo QC Fail cho {key}.",
            changes=changes,
            next_actions=[],
        )

    # -------------------------------------------------------------------------
    # Flow & UAT
    # -------------------------------------------------------------------------

    def flow_reschedule(
        self,
        story_key: str | None = None,
        new_due: date | None = None,
        reason: str = "",
        note: str = "",
        *,
        key: str | None = None,
        proposed_due: date | None = None,
        dry_run: bool = False,
    ) -> ActionResult:
        actual_key = key or story_key
        actual_due = proposed_due or new_due
        if not actual_key:
            return ActionResult(
                ok=False,
                message="Key story không được để trống.",
                changes=[],
                next_actions=[],
            )
        if actual_due is None:
            return ActionResult(
                ok=False,
                message="Hạn mới (proposed_due/new_due) không được để trống.",
                changes=[],
                next_actions=[],
            )

        if not reason or not reason.strip():
            return ActionResult(
                ok=False,
                message="Lý do dời hạn luồng không được để trống.",
                changes=[],
                next_actions=[],
            )

        issue = self._get_issue(actual_key)
        if issue.type != "story":
            return ActionResult(
                ok=False,
                message=f"Issue {actual_key} không phải là Story.",
                changes=[],
                next_actions=[],
            )
        if actual_due < self._today():
            return ActionResult(
                ok=False,
                message=f"Không thể dời Due Date về ngày trong quá khứ ({actual_due}).",
                changes=[],
                next_actions=[],
            )

        if issue.status in ("open", "analyzing"):
            matched, avail = self._find_transition(actual_key, "set_due")
            if not matched:
                return self._unavailable_result(actual_key, "set_due", avail)

            changes = [
                f"Đặt Due Date = {actual_due}",
                f"Lý do: {reason}",
            ]
            if dry_run:
                return ActionResult(
                    ok=True,
                    message=f"[Dry-run] Sẽ đặt Due Date cho {actual_key}",
                    changes=changes,
                    next_actions=[],
                )

            payload = issue_fields_for_write(self.cfg, due_date=actual_due)
            comment_text = f"Đặt Due Date: {actual_due}. Lý do: {reason}"
            if note:
                comment_text += f". Ghi chú: {note}"
            err = self._do_transition(
                actual_key, matched, fields=payload, comment=comment_text
            )
            if err:
                return err

            return ActionResult(
                ok=True,
                message=f"Đã đặt Due Date thành công cho {actual_key}.",
                changes=changes,
                next_actions=[],
            )

        matched, avail = self._find_transition(actual_key, "request_reschedule")
        if not matched:
            return self._unavailable_result(actual_key, "request_reschedule", avail)

        changes = [
            f"Yêu cầu dời Due Date sang {actual_due}",
            f"Lý do: {reason}",
        ]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ yêu cầu dời Due Date cho {actual_key}",
                changes=changes,
                next_actions=["decide_reschedule"],
            )

        payload = issue_fields_for_write(
            self.cfg,
            proposed_end=actual_due,
            reschedule_reason=reason,
        )
        err = self._do_transition(
            actual_key, matched, fields=payload, comment=note if note else None
        )
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã gửi yêu cầu dời Due Date cho {actual_key}.",
            changes=changes,
            next_actions=["decide_reschedule"],
        )

    def story_step(
        self,
        key: str,
        step: str,
        comment: str | None = None,
        *,
        dry_run: bool = False,
        identity: Identity | None = None,
    ) -> ActionResult:
        valid_steps = (
            "analysis_done",
            "reopen_analysis",
            "ready_for_dev",
            "close_epic",
        )
        if step not in valid_steps:
            return ActionResult(
                ok=False,
                message=(
                    f"step '{step}' không hợp lệ. "
                    f"Chỉ chấp nhận một trong 4 bước: {', '.join(valid_steps)}."
                ),
                changes=[],
                next_actions=[],
            )

        raw, issue = self._get_raw_and_issue(key)

        proj = issue.project.upper()
        user_roles = identity.roles.get(proj, set()) if identity else set()
        if identity is None or (not identity.is_lead and "lead_ba" not in user_roles):
            return ActionResult(
                ok=False,
                message="Bước này do BA hoặc Lead làm.",
                changes=[],
                next_actions=[],
            )

        if step == "analysis_done":
            if issue.type != "story":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue {key} không phải là Story "
                        f"(loại hiện tại: {issue.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if issue.status != "open":
                status_display = self.cfg.statuses.get(
                    issue.status, issue.status.title()
                )
                if issue.status == "analyzing":
                    fitting = "ready_for_dev hoặc reopen_analysis"
                else:
                    fitting = ""
                return ActionResult(
                    ok=False,
                    message=f"Story {key} đã {status_display}; "
                    + _next_ba_step(fitting),
                    changes=[],
                    next_actions=[],
                )

            gaps: list[str] = []
            missing: list[str] = []
            if len(issue.components) == 0:
                gaps.append("chưa có Component (Actor)")
                missing.append("component")
            elif len(issue.components) > 1:
                gaps.append(
                    f"có {len(issue.components)} Components (chỉ cho phép đúng 1)"
                )
                missing.append("component")

            if not issue.qc_owner:
                gaps.append("chưa có QC Owner")
                missing.append("qc_owner")

            desc = (raw.get("fields", {}).get("description") or "").strip()
            if not desc:
                gaps.append("mô tả (description) trống")
                missing.append("description")

            if gaps:
                gap_msg = "; ".join(gaps)
                return ActionResult(
                    ok=False,
                    message=f"Story {key} thiếu thông tin: {gap_msg}.",
                    changes=[],
                    next_actions=[],
                    missing=missing,
                    actions=_story_gap_actions(key, missing) or None,
                )

            warning: str | None = None
            if not has_ac_heading(desc):
                warning = "Mô tả chưa có mục Acceptance Criteria"

            changes = ["Open → Analyzed (Analysis Done)"]
            if warning:
                changes.append(warning)
            next_actions = ["ready_for_dev"]

        elif step == "reopen_analysis":
            if issue.type != "story":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue {key} không phải là Story "
                        f"(loại hiện tại: {issue.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if issue.status != "analyzing":
                status_display = self.cfg.statuses.get(
                    issue.status, issue.status.title()
                )
                if issue.status == "open":
                    fitting = "analysis_done"
                else:
                    fitting = ""
                return ActionResult(
                    ok=False,
                    message=(
                        f"Story {key} đang ở trạng thái {status_display}; "
                        + _next_ba_step(fitting)
                    ),
                    changes=[],
                    next_actions=[],
                )

            if not comment or not comment.strip():
                return ActionResult(
                    ok=False,
                    message="Comment (lý do mở lại phân tích) là bắt buộc.",
                    changes=[],
                    next_actions=[],
                    missing=["comment"],
                )

            changes = ["Analyzed → Open (Reopen Analysis)"]
            next_actions = ["analysis_done"]

        elif step == "ready_for_dev":
            if issue.type != "story":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue {key} không phải là Story "
                        f"(loại hiện tại: {issue.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if issue.status != "analyzing":
                status_display = self.cfg.statuses.get(
                    issue.status, issue.status.title()
                )
                if issue.status == "open":
                    fitting = "analysis_done"
                else:
                    fitting = ""
                return ActionResult(
                    ok=False,
                    message=(
                        f"Story {key} đang ở trạng thái {status_display}; "
                        + _next_ba_step(fitting)
                    ),
                    changes=[],
                    next_actions=[],
                )

            gaps = []
            missing = []
            if len(issue.components) == 0:
                gaps.append("chưa có Component (Actor)")
                missing.append("component")
            elif len(issue.components) > 1:
                gaps.append(
                    f"có {len(issue.components)} Components (chỉ cho phép đúng 1)"
                )
                missing.append("component")

            if not issue.due_date:
                gaps.append("chưa có Due Date")
                missing.append("due_date")

            if not issue.qc_owner:
                gaps.append("chưa có QC Owner")
                missing.append("qc_owner")

            raw_subtasks = raw.get("fields", {}).get("subtasks")
            if raw_subtasks is None:
                raw_subtasks = self.gateway.get_subtasks(key)

            dev_task_types = set(self.cfg.issue_types.get("dev_task", ["Dev Task"]))
            dev_tasks: list[Issue] = []
            for st in raw_subtasks:
                st_key = st.get("key")
                if not st_key:
                    continue
                st_raw, st_issue = self._get_raw_and_issue(st_key)
                st_raw_type = (
                    st_raw.get("fields", {}).get("issuetype", {}).get("name", "")
                )
                is_dt = (st_issue.type == "dev_task") or (st_raw_type in dev_task_types)
                if is_dt and st_issue.status != "cancelled":
                    dev_tasks.append(st_issue)

            if not dev_tasks:
                gaps.append("chưa có Dev Task nào")
                missing.append("dev_task")
            else:
                for dt in dev_tasks:
                    dt_lacks = []
                    if not dt.part:
                        dt_lacks.append("Part")
                    if not dt.estimate_seconds or dt.estimate_seconds <= 0:
                        dt_lacks.append("Original Estimate")
                    if dt_lacks:
                        lacks_str = " và ".join(dt_lacks)
                        gaps.append(f"Dev Task {dt.key} thiếu {lacks_str}")
                        missing.append(dt.key)

            if gaps:
                gap_msg = "; ".join(gaps)
                return ActionResult(
                    ok=False,
                    message=f"Story {key} thiếu thông tin: {gap_msg}.",
                    changes=[],
                    next_actions=[],
                    missing=missing,
                    actions=_story_gap_actions(key, missing) or None,
                )

            changes = ["Analyzed → Ready For Dev (Ready For Dev)"]
            next_actions = []

        elif step == "close_epic":
            if issue.type != "epic":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue {key} không phải là Epic (loại hiện tại: {issue.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if issue.status != "in_progress":
                status_display = self.cfg.statuses.get(
                    issue.status, issue.status.title()
                )
                return ActionResult(
                    ok=False,
                    message=(
                        f"Epic {key} đang ở trạng thái {status_display}; "
                        "bước close_epic chỉ áp dụng khi "
                        "Epic ở trạng thái Dev In Progress."
                    ),
                    changes=[],
                    next_actions=[],
                )

            epic_link_id = self.cfg.fields.get("epic_link")
            if epic_link_id:
                cf_match = re.search(r"\d+", epic_link_id)
                cf_id = cf_match.group(0) if cf_match else epic_link_id
                jql_epic = f'cf[{cf_id}] = "{key}"'
            else:
                jql_epic = f'"Epic Link" = "{key}"'

            children = self.gateway.search(
                jql_epic, fields=["key", "status", "summary", "issuetype"]
            )
            open_issues: list[tuple[str, str]] = []
            for child in children:
                c_key = child.get("key")
                if c_key == key:
                    continue
                st_fields = child.get("fields", {}).get("status", {})
                st_name = st_fields.get("name", "")
                logical_st = self.cfg.status_logical(st_name) or st_name.lower()
                if logical_st not in ("done", "cancelled"):
                    open_issues.append((c_key, st_name or logical_st))

            if open_issues:
                open_strs = [f"{k} ({s})" for k, s in open_issues[:10]]
                remaining = len(open_issues) - 10
                if remaining > 0:
                    open_desc = ", ".join(open_strs) + f" và {remaining} issue khác"
                else:
                    open_desc = ", ".join(open_strs)
                return ActionResult(
                    ok=False,
                    message=f"Epic {key} còn issue chưa hoàn thành: {open_desc}.",
                    changes=[],
                    next_actions=[],
                    missing=[k for k, _ in open_issues],
                )

            changes = ["Dev In Progress → Done (Close Epic)"]
            next_actions = []

        matched, avail_names = self._find_transition(key, step)
        if not matched:
            return self._unavailable_result(key, step, avail_names)

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[DRY-RUN] Sẽ thực hiện transition '{matched}' cho {key}.",
                changes=changes,
                next_actions=next_actions,
            )

        err = self._do_transition(key, matched, comment=comment)
        if err is not None:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã thực hiện transition '{matched}' cho {key}.",
            changes=changes,
            next_actions=next_actions,
        )

    def uat(
        self,
        epic_key: str,
        actor: str,
        action: Literal["start", "signoff", "fail"],
        note: str,
        story_keys: list[str] | None = None,
        bugs: dict[str, list[str]] | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if action in ("signoff", "fail") and (not note or not note.strip()):
            return ActionResult(
                ok=False,
                message=f"Comment (ghi chú) bắt buộc cho UAT {action}.",
                changes=[],
                next_actions=[],
            )

        actor_code = actor.split(" - ")[0].strip()
        proj_key = epic_key.split("-")[0]
        story_types = ", ".join(f'"{t}"' for t in self.cfg.issue_types["story"])
        jql = (
            f'project = "{proj_key}" AND issuetype in ({story_types}) '
            f'AND ("Epic Link" = "{epic_key}" OR parent = "{epic_key}")'
        )
        raw_issues = self.gateway.search(jql, fields=["*all"])

        actor_stories: list[Issue] = []
        for raw in raw_issues:
            iss = issue_from_json(raw, self.cfg)
            if iss.type == "story" and (
                iss.epic_key == epic_key or iss.parent_key == epic_key
            ):
                if iss.actor_code == actor_code or actor_code in [
                    c.split(" - ")[0].strip() for c in iss.components
                ]:
                    actor_stories.append(iss)

        if not actor_stories:
            return ActionResult(
                ok=False,
                message=(
                    f"Không tìm thấy Story nào của actor '{actor}' "
                    f"trong epic {epic_key}."
                ),
                changes=[],
                next_actions=[],
            )

        target_stories: list[Issue] = []
        if action == "start":
            required_status = "ready_for_uat"
            trans_logical = "client_uat"
            if story_keys:
                for k in story_keys:
                    matched_s = next((s for s in actor_stories if s.key == k), None)
                    if not matched_s:
                        return ActionResult(
                            ok=False,
                            message=(
                                f"Story {k} không thuộc actor '{actor}' "
                                f"trong epic {epic_key}."
                            ),
                            changes=[],
                            next_actions=[],
                        )
                    if matched_s.status != required_status:
                        return ActionResult(
                            ok=False,
                            message=(
                                f"Story {k} không ở trạng thái Ready For UAT "
                                f"(hiện tại: {matched_s.status})."
                            ),
                            changes=[],
                            next_actions=[],
                        )
                    target_stories.append(matched_s)
            else:
                target_stories = [
                    s for s in actor_stories if s.status == required_status
                ]

        elif action == "signoff":
            required_status = "client_uat"
            trans_logical = "uat_signoff"
            if story_keys:
                for k in story_keys:
                    matched_s = next((s for s in actor_stories if s.key == k), None)
                    if not matched_s:
                        return ActionResult(
                            ok=False,
                            message=(
                                f"Story {k} không thuộc actor '{actor}' "
                                f"trong epic {epic_key}."
                            ),
                            changes=[],
                            next_actions=[],
                        )
                    if matched_s.status != required_status:
                        return ActionResult(
                            ok=False,
                            message=(
                                f"Story {k} không ở trạng thái Đang UAT "
                                f"(Wait For Review) (hiện tại: {matched_s.status})."
                            ),
                            changes=[],
                            next_actions=[],
                        )
                    target_stories.append(matched_s)
            else:
                not_in_uat = [
                    s
                    for s in actor_stories
                    if s.status != required_status and not s.is_resolved
                ]
                if not_in_uat:
                    keys_str = ", ".join(s.key for s in not_in_uat)
                    return ActionResult(
                        ok=False,
                        message=(
                            "Không thể ký UAT: còn Story của actor chưa ở "
                            f"trạng thái Đang UAT (Wait For Review): {keys_str}."
                        ),
                        changes=[],
                        next_actions=[],
                    )
                target_stories = [
                    s for s in actor_stories if s.status == required_status
                ]

        elif action == "fail":
            if not story_keys:
                return ActionResult(
                    ok=False,
                    message=(
                        "Hành động UAT Fail bắt buộc phải cung cấp "
                        "danh sách story_keys."
                    ),
                    changes=[],
                    next_actions=[],
                )
            required_status = "client_uat"
            trans_logical = "uat_fail"
            for k in story_keys:
                matched_s = next((s for s in actor_stories if s.key == k), None)
                if not matched_s:
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Story {k} không thuộc actor '{actor}' "
                            f"trong epic {epic_key}."
                        ),
                        changes=[],
                        next_actions=[],
                    )
                if matched_s.status != required_status:
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Story {k} không ở trạng thái Đang UAT "
                            f"(Wait For Review) (hiện tại: {matched_s.status})."
                        ),
                        changes=[],
                        next_actions=[],
                    )
                s_bugs = (bugs or {}).get(k, [])
                if not s_bugs and not self._has_open_bug_subtask(matched_s):
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Story {k} chưa có bug nào được khai báo và không "
                            "có Bug sub-task mở cho UAT Fail."
                        ),
                        changes=[],
                        next_actions=[],
                    )
                target_stories.append(matched_s)
        else:
            return ActionResult(
                ok=False,
                message=f"Hành động UAT không hợp lệ: {action}",
                changes=[],
                next_actions=[],
            )

        if not target_stories:
            return ActionResult(
                ok=False,
                message=(
                    f"Không có Story nào của actor '{actor}' phù hợp để "
                    f"thực hiện UAT {action}."
                ),
                changes=[],
                next_actions=[],
            )

        trans_name = self.cfg.transitions[trans_logical]
        for s in target_stories:
            matched_trans, avail = self._find_transition(s.key, trans_logical)
            if not matched_trans:
                avail_str = ", ".join(avail)
                return ActionResult(
                    ok=False,
                    message=(
                        f"Transition '{trans_name}' không khả dụng cho {s.key}. "
                        f"Các transition hiện có: {avail_str}."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if action == "signoff":
            missing_release = self._release_gate_missing(
                [s.key for s in target_stories]
            )
            if missing_release:
                return ActionResult(
                    ok=False,
                    message=(
                        "Chưa ký UAT được: Story chưa deploy production "
                        "(cần card Release đã Done): "
                        + "; ".join(missing_release)
                        + ". Dev tạo card bằng eggs_release, log work merge/"
                        "deploy rồi eggs_finish card đó."
                    ),
                    changes=[],
                    next_actions=["eggs_release"],
                )

        changes = [f"UAT {action} cho {s.key}" for s in target_stories]
        if dry_run:
            return ActionResult(
                ok=True,
                message=(
                    f"[Dry-run] Sẽ xử lý UAT {action} cho {len(target_stories)} Story"
                ),
                changes=changes,
                next_actions=[],
            )

        bug_type_name = self.cfg.issue_types["bug_sub"][0]
        for s in target_stories:
            if action == "fail":
                for b in (bugs or {}).get(s.key, []):
                    code = s.actor_code or "FLOW"
                    self.gateway.create_issue(
                        {
                            "project": {"key": s.project},
                            "issuetype": {"name": bug_type_name},
                            "summary": f"[{code}][BUG] {b}",
                            "parent": {"key": s.key},
                        }
                    )
            err = self._do_transition(s.key, trans_name, comment=note if note else None)
            if err:
                return err

        story_keys_str = ", ".join(s.key for s in target_stories)
        return ActionResult(
            ok=True,
            message=(
                f"Đã xử lý UAT {action} thành công cho {len(target_stories)} "
                f"Story ({story_keys_str})."
            ),
            changes=changes,
            next_actions=[],
        )

    # -------------------------------------------------------------------------
    # Release card: merge / conflict / deploy work after QC (27/11)
    # -------------------------------------------------------------------------

    def _release_cards(self, raw: dict) -> list[tuple[str, str]]:
        """(key, logical status) of Ad-hoc Tasks linked to raw by type Release."""
        link_name = self.cfg.link_types.get("release", "Release")
        adhoc_names = {
            n.lower() for n in self.cfg.issue_types.get("adhoc", ["Ad-hoc Task"])
        }
        cards: list[tuple[str, str]] = []
        for link in (raw.get("fields") or {}).get("issuelinks") or []:
            if (link.get("type") or {}).get("name") != link_name:
                continue
            other = link.get("outwardIssue") or link.get("inwardIssue") or {}
            f = other.get("fields") or {}
            if ((f.get("issuetype") or {}).get("name") or "").lower() not in (
                adhoc_names
            ):
                continue
            status = (f.get("status") or {}).get("name") or ""
            logical = self.cfg.status_logical(status) or status
            cards.append((other.get("key", ""), logical))
        return cards

    def _release_gate_missing(self, story_keys: list[str]) -> list[str]:
        """Stories (in a gated project) without a Done Release card, with why."""
        missing: list[str] = []
        for key in story_keys:
            if key.split("-")[0].upper() not in self.cfg.release_gate_projects:
                continue
            cards = self._release_cards(self.gateway.get_issue(key))
            # A redeploy (after a UAT fail) is a new card: an older Done card
            # must not unlock sign-off while the new one is still open.
            open_cards = [k for k, st in cards if st not in ("done", "cancelled")]
            if open_cards:
                missing.append(
                    f"{key} (card Release {', '.join(open_cards)} chưa Done)"
                )
            elif not any(st == "done" for _, st in cards):
                missing.append(f"{key} (chưa có card Release)")
        return missing

    def release(
        self,
        stories: list[str],
        *,
        release: str | None = None,
        summary: str | None = None,
        estimate: str | None = None,
        deploy_date: date | None = None,
        creator: str | None = None,
        creator_roles: set[str] | None = None,
        is_lead: bool = False,
        dry_run: bool = False,
    ) -> ActionResult:
        """Create (or extend) an Ad-hoc Task [Release] that releases Stories."""

        def refuse(message: str, missing: list[str] | None = None) -> ActionResult:
            return ActionResult(
                ok=False,
                message=message,
                changes=[],
                next_actions=[],
                missing=missing or [],
            )

        keys = list(dict.fromkeys(k.strip().upper() for k in stories if k.strip()))
        if not keys:
            return refuse("Cần ít nhất một Story để release.", ["stories"])
        projects = {k.split("-")[0] for k in keys}
        if len(projects) != 1:
            return refuse(
                "Các Story phải cùng một dự án (mỗi dự án một card Release): "
                + ", ".join(keys)
            )
        project = projects.pop()
        if project not in self.cfg.projects:
            return refuse(f"Dự án {project} không có trong cấu hình.")
        roles = set(creator_roles or [])
        if not is_lead and not roles & {"dev", "lead_ba"}:
            return refuse(f"Chỉ Dev (hoặc BA/Lead) của {project} mới tạo card Release.")

        allowed = {"ready_for_uat", "client_uat"}
        bad: list[str] = []
        existing: dict[str, list[tuple[str, str]]] = {}
        for k in keys:
            try:
                raw, iss = self._get_raw_and_issue(k)
            except Exception:  # noqa: BLE001
                return refuse(f"Không tìm thấy Story {k}.")
            if iss.type != "story":
                return refuse(f"{k} không phải Story (card Release chỉ gắn Story).")
            if iss.status not in allowed:
                label = self.cfg.statuses.get(iss.status, iss.status)
                bad.append(f"{k} ({label})")
            existing[k] = self._release_cards(raw)
        if bad:
            return refuse(
                "Chỉ release Story đã QC Pass (Ready For UAT hoặc Wait For Review). "
                "Chưa đủ điều kiện: " + ", ".join(bad) + "."
            )

        link_name = self.cfg.link_types.get("release", "Release")
        changes: list[str] = []
        card_key: str | None = None
        if release:
            card_key = release.strip().upper()
            try:
                card = self._get_issue(card_key)
            except Exception:  # noqa: BLE001
                return refuse(f"Không tìm thấy card Release {card_key}.")
            if (
                card.type != "adhoc"
                or card.project != project
                or not card.summary.strip().lower().startswith("[release]")
            ):
                return refuse(
                    f"{card_key} phải là Ad-hoc Task [Release] của dự án {project}."
                )
            if card.is_resolved:
                return refuse(
                    f"Card {card_key} đã {card.status}; tạo card Release mới "
                    "cho lần deploy này (bỏ tham số release)."
                )
            to_link = [k for k in keys if card_key not in {c for c, _ in existing[k]}]
            if not to_link:
                return refuse(f"Các Story đã gắn với {card_key}.")
        else:
            to_link = keys
            title = (summary or "").strip() or ("Deploy " + ", ".join(keys))
            if not title.lower().startswith("[release]"):
                title = f"[Release] {title}"
            changes.append(f"Tạo Ad-hoc Task: {title} (người làm: {creator})")
        changes += [f"Link {card_key or 'card mới'} releases {k}" for k in to_link]
        schedule_day = deploy_date or self._today()
        if not release and estimate:
            changes.append(f"Lên lịch {schedule_day.isoformat()}, estimate {estimate}")

        notes = [
            f"{k} đã có card Release {', '.join(c for c, _ in existing[k])}"
            for k in to_link
            if existing[k]
        ]
        if release and (estimate or deploy_date):
            notes.append(f"bỏ qua estimate/deploy_date vì {card_key} đã có lịch riêng")
        if dry_run:
            msg = f"[Dry-run] Sẽ release {len(to_link)} Story của {project}."
            if notes:
                msg += " Lưu ý: " + "; ".join(notes) + "."
            return ActionResult(ok=True, message=msg, changes=changes, next_actions=[])

        if not release:
            description = (
                "Card Release: merge, xử lý conflict, deploy production.\n"
                "Story: " + ", ".join(keys) + "\n"
                "Log work merge/deploy vào card này rồi Finish; Story chỉ UAT "
                "Sign-off được khi card này Done."
            )
            card_key = self._find_recently_created_issue(
                project, title, creator, assignee=creator
            )
            if not card_key:
                fields: dict[str, Any] = {
                    "project": {"key": project},
                    "issuetype": {
                        "name": self.cfg.issue_types.get("adhoc", ["Ad-hoc Task"])[0]
                    },
                    "summary": title,
                    "description": description,
                }
                if creator:
                    fields["assignee"] = {"name": creator}
                card_key = self.gateway.create_issue(fields)
        if card_key is None:
            return refuse("Không tạo được card Release.")
        # A retry finds the card created last time: skip Stories linked already.
        to_link = [k for k in to_link if card_key not in {c for c, _ in existing[k]}]
        linked: list[str] = []
        for k in to_link:
            try:
                # Jira REST: inwardIssue gets the outward phrase, so
                # "<card> releases <story>".
                self.gateway.link(link_name, inward_key=card_key, outward_key=k)
                linked.append(k)
            except Exception as exc:  # noqa: BLE001
                return ActionResult(
                    ok=False,
                    message=(
                        f"Card {card_key}: chưa link được tới {k} "
                        f"({exc}). Đã link: {', '.join(linked) or 'chưa có'}. "
                        f"Thử lại với release={card_key} để không tạo card mới."
                    ),
                    changes=[f"Card Release {card_key}"],
                    next_actions=[],
                )

        done = [f"Card Release {card_key}"] + [
            f"{card_key} releases {k}" for k in linked
        ]
        next_steps = "eggs_start, log work merge/deploy, eggs_finish"
        if not release and estimate:
            sched = self.schedule(card_key, schedule_day, schedule_day, estimate)
            if sched.ok:
                done.append(f"Lên lịch {schedule_day.isoformat()} ({estimate})")
            else:
                next_steps = "eggs_schedule, " + next_steps
                done.append(f"Chưa lên lịch: {sched.message}")
        elif not release:
            next_steps = "eggs_schedule, " + next_steps
        msg = (
            f"Đã gắn {', '.join(linked)} vào card Release {card_key}. "
            f"Tiếp theo trên {card_key}: {next_steps}. "
            "Story chỉ UAT Sign-off được khi card này Done."
        )
        if notes:
            msg += " Lưu ý: " + "; ".join(notes) + "."
        return ActionResult(ok=True, message=msg, changes=done, next_actions=[])

    # -------------------------------------------------------------------------
    # Lead-BA
    # -------------------------------------------------------------------------

    def decide_reschedule(
        self,
        key: str,
        *,
        approve: bool,
        note: str,
        new_end: date | None = None,
        dry_run: bool = False,
    ) -> ActionResult:
        issue = self._get_issue(key)
        if issue.reschedule_status != self.cfg.reschedule_pending_value:
            return ActionResult(
                ok=False,
                message=(
                    f"Issue {key} không ở trạng thái chờ duyệt dời lịch "
                    f"(reschedule_status = {issue.reschedule_status}, "
                    f"kỳ vọng: {self.cfg.reschedule_pending_value})."
                ),
                changes=[],
                next_actions=[],
            )

        current_user = self.gateway.current_user()
        if (
            approve
            and issue.reschedule_requester
            and current_user.lower() == issue.reschedule_requester.lower()
        ):
            return ActionResult(
                ok=False,
                message=(
                    "Người yêu cầu không được tự duyệt yêu cầu dời lịch của chính mình."
                ),
                changes=[],
                next_actions=[],
            )

        if not approve and (not note or not note.strip()):
            return ActionResult(
                ok=False,
                message="Ghi chú (comment) bắt buộc khi từ chối yêu cầu dời lịch.",
                changes=[],
                next_actions=[],
            )

        trans_logical = "approve_reschedule" if approve else "reject_reschedule"
        matched, avail = self._find_transition(key, trans_logical)
        if not matched:
            return self._unavailable_result(key, trans_logical, avail)

        override_end = (
            new_end if approve and new_end and new_end != issue.proposed_end else None
        )
        if approve:
            changes = [
                f"Phê duyệt dời lịch cho {key}",
                f"Cập nhật hạn mới = {override_end or issue.proposed_end}",
            ]
            if override_end:
                changes.insert(
                    1,
                    f"Đổi ngày đề xuất {issue.proposed_end} → {override_end} "
                    "trước khi duyệt",
                )
        else:
            changes = [f"Từ chối dời lịch cho {key}"]

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ quyết định dời lịch cho {key}",
                changes=changes,
                next_actions=[],
            )

        if approve:
            if override_end:
                # Approve Reschedule copies Proposed End into Planned End.
                self.gateway.update_fields(
                    key, issue_fields_for_write(self.cfg, proposed_end=override_end)
                )
            err = self._do_transition(
                key,
                matched,
                comment=f"Phê duyệt dời lịch: {note}" if note else None,
            )
            if err:
                return err
        else:
            err = self._do_transition(key, matched, comment=f"Từ chối dời lịch: {note}")
            if err:
                return err

        return ActionResult(
            ok=True,
            message=f"Đã xử lý quyết định dời lịch cho {key}.",
            changes=changes,
            next_actions=[],
        )

    def cancel(
        self,
        key: str,
        reason: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not reason or not reason.strip():
            return ActionResult(
                ok=False,
                message="Lý do hủy (comment) là bắt buộc và không được để trống.",
                changes=[],
                next_actions=[],
            )

        self._get_issue(key)
        matched, avail = self._find_transition(key, "cancel")
        if not matched:
            return self._unavailable_result(key, "cancel", avail)

        changes = [f"Hủy issue {key}", f"Lý do: {reason}"]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ hủy {key}",
                changes=changes,
                next_actions=[],
            )

        err = self._do_transition(key, matched, comment=f"Hủy: {reason}")
        if err:
            return err
        return ActionResult(
            ok=True,
            message=f"Đã hủy {key}.",
            changes=changes,
            next_actions=[],
        )

    # -------------------------------------------------------------------------
    # Triage
    # -------------------------------------------------------------------------

    def triage_open(
        self,
        project: str,
        text: str,
        source_url: str,
        reported_by: str,
        reported_at: datetime | None = None,
        assignee: str | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        missing = [
            name
            for name, value in (
                ("source_url", source_url),
                ("reported_by", reported_by),
            )
            if not value or not str(value).strip()
        ]
        if missing:
            return ActionResult(
                ok=False,
                message=(
                    "Phản ánh cần link tin nhắn gốc (source_url) và tên người báo "
                    "(reported_by) để truy lại và trả lời khách."
                ),
                changes=[],
                next_actions=[],
                missing=missing,
            )
        expected_summary = self.cfg.ops_epic_summary.format(
            month=self._today().month, year=self._today().year
        )
        epic_types = ", ".join(f'"{t}"' for t in self.cfg.issue_types["epic"])
        jql = f'project = "{project}" AND issuetype in ({epic_types})'
        raw_issues = self.gateway.search(jql, fields=["*all"])

        ops_epic: Issue | None = None
        for raw in raw_issues:
            iss = issue_from_json(raw, self.cfg)
            if iss.type == "epic" and iss.summary == expected_summary:
                ops_epic = iss
                break

        if not ops_epic:
            return ActionResult(
                ok=False,
                message=(
                    f"Không tìm thấy Epic [OPS] tháng hiện tại cho dự án {project} "
                    f"({expected_summary}). "
                    "Vui lòng chạy eggs-guardian hoặc tạo Epic [OPS] trước."
                ),
                changes=[],
                next_actions=[],
            )

        proj_cfg = self.cfg.projects.get(project)
        if not proj_cfg:
            return ActionResult(
                ok=False,
                message=f"Dự án {project} chưa được khai báo cấu hình.",
                changes=[],
                next_actions=[],
            )
        assignee = (assignee or "").strip() or None
        if assignee and hasattr(self.gateway, "user_exists"):
            if not self.gateway.user_exists(assignee):
                return ActionResult(
                    ok=False,
                    message=f"User {assignee} không tồn tại trên Jira.",
                    changes=[],
                    next_actions=[],
                )

        assign_changes = [f"Gán Assignee = {assignee}"] if assignee else []
        changes = [
            f"Tạo User Report trong Epic {ops_epic.key}",
            *assign_changes,
            "Chuyển trạng thái Start Triage",
        ]
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ tạo User Report trong Epic {ops_epic.key}",
                changes=changes,
                next_actions=["triage_close"],
            )

        report_type_name = self.cfg.issue_types["report"][0]
        summary, summary_cut = clip(text)
        cut_note = (
            " Tiêu đề dài quá 250 ký tự nên đã rút gọn; toàn văn nằm trong mô tả."
            if summary_cut
            else ""
        )
        create_fields: dict[str, Any] = {
            "project": {"key": project},
            "issuetype": {"name": report_type_name},
            "summary": summary,
        }
        if summary_cut:
            create_fields["description"] = text
        if assignee:
            create_fields["assignee"] = {"name": assignee}
        if self.cfg.fields.get("epic_link"):
            create_fields[self.cfg.fields["epic_link"]] = ops_epic.key
        if self.cfg.fields.get("report_source"):
            create_fields[self.cfg.fields["report_source"]] = source_url
        if self.cfg.fields.get("reported_by"):
            create_fields[self.cfg.fields["reported_by"]] = reported_by
        if self.cfg.fields.get("reported_at"):
            rep_dt = reported_at or datetime.now(ZoneInfo(self.cfg.timezone))
            dt_payload = issue_fields_for_write(self.cfg, reported_at=rep_dt)
            create_fields[self.cfg.fields["reported_at"]] = dt_payload[
                self.cfg.fields["reported_at"]
            ]

        new_key = self.gateway.create_issue(create_fields)

        matched, avail = self._find_transition(new_key, "start_triage")
        if not matched:
            avail_str = ", ".join(avail) if avail else "(không có)"
            warn_msg = (
                f"Đã tạo phản ánh {new_key}, nhưng transition 'Start Triage' "
                f"không khả dụng (các transition: {avail_str}). "
                "Phản ánh vẫn đang ở trạng thái Open và được theo dõi."
                f"{cut_note}"
            )
            return ActionResult(
                ok=True,
                message=warn_msg,
                changes=[
                    f"Tạo User Report trong Epic {ops_epic.key}",
                    *assign_changes,
                ],
                next_actions=["triage_close"],
            )

        err = self._do_transition(new_key, matched)
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã tạo phản ánh {new_key} và bắt đầu triage.{cut_note}",
            changes=changes,
            next_actions=["triage_close"],
        )

    def triage_close(
        self,
        key: str,
        verdict: Literal[
            "bug",
            "guidance",
            "feature",
            "data_fix",
            "duplicate",
            "cannot_reproduce",
            "third_party",
        ],
        note: str,
        time_spent: str,
        bug_story_key: str | None = None,
        bug_summary: str | None = None,
        link_key: str | None = None,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if not note or not note.strip():
            return ActionResult(
                ok=False,
                message="Ghi chú (note) bắt buộc và không được để trống.",
                changes=[],
                next_actions=[],
            )
        if not time_spent or not time_spent.strip():
            return ActionResult(
                ok=False,
                message=(
                    "Thời gian làm việc (time_spent) bắt buộc và không được để trống."
                ),
                changes=[],
                next_actions=[],
            )

        report = self._get_issue(key)
        if report.type != "report":
            return ActionResult(
                ok=False,
                message=f"Issue {key} không phải là User Report.",
                changes=[],
                next_actions=[],
            )
        if report.is_resolved:
            return ActionResult(
                ok=False,
                message=f"User Report {key} đã được xử lý (resolved).",
                changes=[],
                next_actions=[],
            )

        if verdict not in self.cfg.report_resolutions:
            return ActionResult(
                ok=False,
                message=(
                    f"Kết luận '{verdict}' không tồn tại trong cấu hình "
                    "report_resolutions."
                ),
                changes=[],
                next_actions=[],
            )

        resolution_name = self.cfg.report_resolutions[verdict]
        reply_suggestion = (
            f"Gợi ý trả lời group chat: 'Chào bạn, phản ánh đã được tiếp nhận "
            f"và xử lý ({resolution_name}). {note}. Cảm ơn bạn đã phản ánh!'"
        )

        ops_epic: Issue | None = None
        bug_story: Issue | None = None

        if verdict == "bug":
            if bug_story_key:
                try:
                    bug_story = self._get_issue(bug_story_key)
                except (JiraError, KeyError, ValueError) as e:
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Issue {bug_story_key} không tồn tại hoặc "
                            f"không thể truy cập: {e}"
                        ),
                        changes=[],
                        next_actions=[],
                    )
                if bug_story.type == "bug":
                    return ActionResult(
                        ok=False,
                        message=(
                            "Bug stand-alone không có Bug con: chưa đạt thì QC Fail "
                            "để trả về Dev; lỗi khác thì tạo Bug stand-alone mới "
                            f'bằng eggs_create_issue(issue_type="bug", '
                            f'related_to="{bug_story_key}").'
                        ),
                        changes=[],
                        next_actions=[],
                    )
                if bug_story.type not in ("story", "adhoc"):
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Issue {bug_story_key} không phải là Story hoặc "
                            "Ad-hoc Task."
                        ),
                        changes=[],
                        next_actions=[],
                    )
                if bug_story.is_resolved:
                    parent_label = (
                        "Story" if bug_story.type == "story" else "Ad-hoc Task"
                    )
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Không thể tạo Bug sub-task dưới {parent_label} đã "
                            "hoàn thành (Done)."
                        ),
                        changes=[],
                        next_actions=[],
                    )
            else:
                expected_summary = self.cfg.ops_epic_summary.format(
                    month=self._today().month, year=self._today().year
                )
                epic_types = ", ".join(f'"{t}"' for t in self.cfg.issue_types["epic"])
                jql = f'project = "{report.project}" AND issuetype in ({epic_types})'
                raw_issues = self.gateway.search(jql, fields=["*all"])
                for raw in raw_issues:
                    iss = issue_from_json(raw, self.cfg)
                    if iss.type == "epic" and iss.summary == expected_summary:
                        ops_epic = iss
                        break
                if not ops_epic:
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Không tìm thấy Epic [OPS] tháng hiện tại cho dự án "
                            f"{report.project} ({expected_summary})."
                        ),
                        changes=[],
                        next_actions=[],
                    )

        elif verdict in ("feature", "data_fix", "duplicate"):
            if not link_key:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Kết luận '{verdict}' bắt buộc phải cung cấp "
                        "link_key để liên kết."
                    ),
                    changes=[],
                    next_actions=[],
                )
            try:
                target_iss = self._get_issue(link_key)
            except (JiraError, KeyError, ValueError):
                return ActionResult(
                    ok=False,
                    message=(
                        f"Không tìm thấy issue {link_key} hoặc bạn không có quyền xem."
                    ),
                    changes=[],
                    next_actions=[],
                )
            if verdict == "feature" and target_iss.type != "story":
                return ActionResult(
                    ok=False,
                    message=(
                        "Link target cho Feature Request phải là Story "
                        f"(hiện tại: {target_iss.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            elif verdict == "data_fix" and target_iss.type != "adhoc":
                return ActionResult(
                    ok=False,
                    message=(
                        "Link target cho Data/Config Fix phải là Ad-hoc Task "
                        f"(hiện tại: {target_iss.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )
            elif verdict == "duplicate" and target_iss.type != "report":
                return ActionResult(
                    ok=False,
                    message=(
                        "Link target cho Duplicate phải là User Report "
                        f"(hiện tại: {target_iss.type})."
                    ),
                    changes=[],
                    next_actions=[],
                )

        matched, avail = self._find_transition(key, "close_report")
        if not matched:
            return self._unavailable_result(key, "close_report", avail)

        changes = [
            f"Log QC time: {time_spent}",
            f"Kết luận: {resolution_name}",
        ]
        if verdict == "bug":
            if bug_story_key:
                parent_label = (
                    "Story"
                    if bug_story and bug_story.type == "story"
                    else "Ad-hoc Task"
                )
                changes.append(
                    f"Tạo Bug sub-task dưới {parent_label} {bug_story_key} "
                    "và liên kết Causes"
                )
            else:
                changes.append(
                    "Tạo Bug stand-alone trong Epic [OPS] và liên kết Causes"
                )
                proj_cfg = self.cfg.projects.get(report.project)
                qc_owner_user = report.assignee or (
                    proj_cfg.triage_owner if proj_cfg else None
                )
                if self.cfg.fields.get("qc_owner"):
                    if qc_owner_user:
                        changes.append(f"QC Owner: {qc_owner_user}")
                    else:
                        changes.append(
                            "Không xác định được QC Owner: Dev sẽ chọn khi Submit QC"
                        )
                else:
                    changes.append("Không có cấu hình fields.qc_owner")
        elif link_key:
            changes.append(f"Liên kết tới {link_key}")
        changes.append("Đóng User Report (Close Report)")

        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ đóng User Report {key}. {reply_suggestion}",
                changes=changes,
                next_actions=[],
            )

        self.gateway.add_worklog(key, time_spent=time_spent, comment=note)

        if verdict == "bug":
            if bug_story_key and bug_story:
                default_code = "BUG" if bug_story.type == "adhoc" else "FLOW"
                actor_code = bug_story.actor_code or default_code
                summary = bug_summary or f"[{actor_code}][BUG] {note}"
                bug_type_name = self.cfg.issue_types["bug_sub"][0]
                bug_key = self.gateway.create_issue(
                    {
                        "project": {"key": bug_story.project},
                        "issuetype": {"name": bug_type_name},
                        "summary": summary,
                        "parent": {"key": bug_story_key},
                    }
                )
                self.gateway.link(
                    self.cfg.link_types["causes"], inward_key=bug_key, outward_key=key
                )
            elif ops_epic:
                bug_type_name = self.cfg.issue_types["bug"][0]
                summary = bug_summary or f"{self.cfg.hotfix_prefix} {note}"
                create_payload: dict[str, Any] = {
                    "project": {"key": report.project},
                    "issuetype": {"name": bug_type_name},
                    "summary": summary,
                }
                if self.cfg.fields.get("epic_link"):
                    create_payload[self.cfg.fields["epic_link"]] = ops_epic.key
                proj_cfg = self.cfg.projects.get(report.project)
                qc_owner_user = report.assignee or (
                    proj_cfg.triage_owner if proj_cfg else None
                )
                qc_field_id = self.cfg.fields.get("qc_owner")
                if qc_field_id and qc_owner_user:
                    create_payload[qc_field_id] = {"name": qc_owner_user}
                bug_key = self.gateway.create_issue(create_payload)
                self.gateway.link(
                    self.cfg.link_types["causes"], inward_key=bug_key, outward_key=key
                )

        elif verdict in ("feature", "data_fix"):
            if link_key:
                self.gateway.link(
                    self.cfg.link_types["relates"], inward_key=key, outward_key=link_key
                )
        elif verdict == "duplicate":
            if link_key:
                self.gateway.link(
                    self.cfg.link_types["duplicates"],
                    inward_key=key,
                    outward_key=link_key,
                )

        err = self._do_transition(
            key,
            matched,
            fields={"resolution": {"name": resolution_name}},
            comment=f"Kết luận triage: {resolution_name}. Ghi chú: {note}",
        )
        if err:
            return err

        return ActionResult(
            ok=True,
            message=f"Đã đóng phản ánh {key}. {reply_suggestion}",
            changes=changes,
            next_actions=[],
        )

    def _find_recently_created_issue(
        self,
        project: str,
        summary: str,
        creator: str | None = None,
        parent_key: str | None = None,
        assignee: str | None = None,
    ) -> str | None:
        try:
            jql = f'project = "{project}" AND created >= "-10m"'
            raw_issues = self.gateway.search(
                jql,
                fields=[
                    "summary",
                    "creator",
                    "reporter",
                    "created",
                    "parent",
                    "assignee",
                ],
            )
            for raw in raw_issues:
                fields = raw.get("fields", {})
                r_sum = fields.get("summary", "")
                if r_sum.strip() != summary.strip():
                    continue
                if parent_key:
                    p = fields.get("parent") or {}
                    if p.get("key") != parent_key:
                        continue
                if assignee:
                    r_asg = fields.get("assignee")
                    asg = r_asg.get("name") if isinstance(r_asg, dict) else r_asg
                    if (asg or "").lower() != assignee.lower():
                        continue
                r_rep = fields.get("reporter")
                rep_name = r_rep.get("name") if isinstance(r_rep, dict) else r_rep
                r_cre = fields.get("creator")
                cre_name = r_cre.get("name") if isinstance(r_cre, dict) else r_cre
                author = cre_name or rep_name
                if creator and author and author.lower() != creator.lower():
                    continue
                return raw.get("key")
        except Exception:  # noqa: BLE001
            return None
        return None

    def create_issue(
        self,
        project: str,
        issue_type: str,
        summary: str,
        description: str | None = None,
        related_to: str | None = None,
        epic: str | None = None,
        component: str | None = None,
        assignee: str | None = None,
        qc_owner: str | None = None,
        priority: str | None = None,
        *,
        creator: str | None = None,
        creator_roles: set[str] | None = None,
        is_lead: bool = False,
        parent: str | None = None,
        dry_run: bool = False,
        part: str | None = None,
        estimate: str | None = None,
        confirm_reopen: bool = False,
    ) -> ActionResult:
        """Tạo issue mới: Bug stand-alone, Story, Ad-hoc Task, Bug con, Dev Task."""
        if issue_type == "dev_task" and project in self.cfg.projects:
            return self.create_dev_task(
                project=project,
                parent=parent,
                summary=summary,
                part=part,
                estimate=estimate,
                description=description,
                assignee=assignee,
                creator=creator,
                creator_roles=creator_roles,
                is_lead=is_lead,
                confirm_reopen=confirm_reopen,
                dry_run=dry_run,
            )
        if project not in self.cfg.projects:
            return ActionResult(
                ok=False,
                message=f"Dự án {project} không có trong cấu hình.",
                changes=[],
                next_actions=[],
            )

        supported_types = ("bug", "story", "adhoc", "bug_sub")
        if issue_type not in supported_types:
            return ActionResult(
                ok=False,
                message=(
                    f"Loại issue '{issue_type}' không hợp lệ. "
                    "Chọn: bug, story, adhoc, bug_sub, dev_task."
                ),
                changes=[],
                next_actions=[],
            )

        parent_issue = None
        if issue_type == "bug_sub":
            if not parent:
                return ActionResult(
                    ok=False,
                    message="bug_sub bắt buộc phải có parent.",
                    changes=[],
                    next_actions=[],
                )
            try:
                parent_issue = self._get_issue(parent)
            except Exception:  # noqa: BLE001
                return ActionResult(
                    ok=False,
                    message=f"Không tìm thấy parent issue {parent}.",
                    changes=[],
                    next_actions=[],
                )
            if parent_issue.project.upper() != project.upper():
                return ActionResult(
                    ok=False,
                    message=f"Parent {parent} phải thuộc cùng dự án {project}.",
                    changes=[],
                    next_actions=[],
                )
            if parent_issue.type == "bug":
                return ActionResult(
                    ok=False,
                    message=(
                        "Bug stand-alone không có Bug con: chưa đạt thì QC Fail "
                        "để trả về Dev; lỗi khác thì tạo Bug stand-alone mới "
                        f'bằng eggs_create_issue(issue_type="bug", '
                        f'related_to="{parent_issue.key}").'
                    ),
                    changes=[],
                    next_actions=[],
                )
            if parent_issue.type not in ("story", "adhoc"):
                return ActionResult(
                    ok=False,
                    message=f"Parent {parent} phải là Story hoặc Ad-hoc Task.",
                    changes=[],
                    next_actions=[],
                )

            parent_status_logical = (
                self.cfg.status_logical(parent_issue.status) or parent_issue.status
            )
            if parent_status_logical == "ready_for_qc":
                return ActionResult(
                    ok=False,
                    message=f"Bắt đầu test trước (eggs_qc_start {parent}).",
                    changes=[],
                    next_actions=[],
                )
            if parent_status_logical != "testing":
                return ActionResult(
                    ok=False,
                    message=(
                        f"Không thể tạo Bug sub-task: {parent} đang ở trạng thái "
                        f"{parent_issue.status}. Chỉ có thể tạo khi đang test "
                        "(Test In Progress). Nếu issue chưa đạt hãy dùng QC Fail, "
                        "hoặc tạo Bug stand-alone mới."
                    ),
                    changes=[],
                    next_actions=[],
                )
        elif parent:
            return ActionResult(
                ok=False,
                message=(
                    f"Chỉ bug_sub mới được có parent "
                    f"(loại {issue_type} không nhận parent)."
                ),
                changes=[],
                next_actions=[],
            )

        default_roles_map = {
            "bug": ["qc", "lead_ba", "dev"],
            "story": ["qc", "lead_ba"],
            "adhoc": ["qc", "lead_ba", "dev"],
            "bug_sub": ["qc", "lead_ba"],
        }
        allowed_roles = set(
            self.cfg.create_roles.get(issue_type, default_roles_map.get(issue_type, []))
        )
        effective_roles = set(creator_roles or [])
        is_parent_qc_owner = (
            issue_type == "bug_sub"
            and parent_issue is not None
            and parent_issue.qc_owner is not None
            and creator is not None
            and parent_issue.qc_owner.lower() == creator.lower()
        )
        if (
            not is_lead
            and not is_parent_qc_owner
            and not (effective_roles & allowed_roles)
        ):
            role_names = ", ".join(sorted(allowed_roles))
            return ActionResult(
                ok=False,
                message=(
                    f"Bạn không có quyền tạo {issue_type} trong dự án {project}. "
                    f"Cần vai trò: {role_names}."
                ),
                changes=[],
                next_actions=[],
            )

        if not summary or not summary.strip():
            return ActionResult(
                ok=False,
                message="Summary không được để trống.",
                changes=[],
                next_actions=[],
            )

        related_issue = None
        if related_to:
            if not related_to.startswith(f"{project}-"):
                return ActionResult(
                    ok=False,
                    message=(
                        f"Issue liên quan {related_to} phải thuộc cùng dự án {project}."
                    ),
                    changes=[],
                    next_actions=[],
                )
            try:
                related_issue = self._get_issue(related_to)
            except Exception:  # noqa: BLE001
                return ActionResult(
                    ok=False,
                    message=f"Không tìm thấy issue liên quan {related_to}.",
                    changes=[],
                    next_actions=[],
                )

        effective_assignee = assignee
        if issue_type == "bug_sub":
            if parent_issue is None:
                return ActionResult(
                    ok=False,
                    message="Parent issue không hợp lệ.",
                    changes=[],
                    next_actions=[],
                )
            if not effective_assignee:
                if parent_issue.type == "adhoc":
                    effective_assignee = parent_issue.assignee
                    if not effective_assignee:
                        return ActionResult(
                            ok=False,
                            message=(
                                f"{parent_issue.key} chưa có người thực hiện. "
                                "Cho biết ai sửa bug này (assignee)."
                            ),
                            missing=["assignee"],
                            changes=[],
                            next_actions=[],
                        )
                elif parent_issue.type == "story":
                    jql = f'parent = "{parent_issue.key}"'
                    dev_tasks = self.gateway.search(
                        jql, fields=["summary", "assignee", "issuetype", "parent"]
                    )
                    candidate_devs: set[str] = set()
                    dev_task_names = set(
                        self.cfg.issue_types.get("dev_task", ["Dev Task"])
                    )
                    for raw in dev_tasks:
                        f = raw.get("fields", {})
                        p = f.get("parent") or {}
                        if p.get("key") != parent_issue.key:
                            continue
                        itype = f.get("issuetype", {})
                        t_name = itype.get("name", "")
                        is_sub = bool(itype.get("subtask", True))
                        is_dev_task = (
                            t_name in dev_task_names
                            or self.cfg.type_logical(t_name, is_subtask=is_sub)
                            == "dev_task"
                            or self.cfg.type_logical(t_name, is_subtask=True)
                            == "dev_task"
                        )
                        if not is_dev_task:
                            continue
                        raw_a = f.get("assignee")
                        a_name = raw_a.get("name") if isinstance(raw_a, dict) else raw_a
                        if a_name:
                            candidate_devs.add(a_name)
                    sorted_candidates = sorted(candidate_devs)
                    if len(sorted_candidates) == 1:
                        effective_assignee = sorted_candidates[0]
                    else:
                        missing_candidates = sorted_candidates or ["assignee"]
                        if len(sorted_candidates) > 1:
                            cand_str = ", ".join(sorted_candidates)
                            msg = (
                                f"Story {parent_issue.key} có nhiều Dev ({cand_str}). "
                                "Vui lòng chỉ định assignee."
                            )
                        else:
                            msg = (
                                f"Story {parent_issue.key} chưa có Dev Task hoặc "
                                "Dev Task chưa gán người thực hiện. "
                                "Vui lòng chỉ định assignee."
                            )
                        return ActionResult(
                            ok=False,
                            message=msg,
                            missing=missing_candidates,
                            changes=[],
                            next_actions=[],
                        )
        elif not effective_assignee and related_issue:
            effective_assignee = related_issue.assignee

        if effective_assignee and hasattr(self.gateway, "user_exists"):
            if not self.gateway.user_exists(effective_assignee):
                return ActionResult(
                    ok=False,
                    message=f"User {effective_assignee} không tồn tại trên Jira.",
                    changes=[],
                    next_actions=[],
                )

        effective_qc_owner = qc_owner
        if issue_type == "bug_sub":
            if not effective_qc_owner:
                effective_qc_owner = (
                    parent_issue.qc_owner if parent_issue else None
                ) or creator
        elif issue_type == "bug":
            if not effective_qc_owner:
                if "qc" in effective_roles:
                    effective_qc_owner = creator
                else:
                    return ActionResult(
                        ok=False,
                        message="Bug stand-alone bắt buộc có QC Owner.",
                        missing=["qc_owner"],
                        changes=[],
                        next_actions=[],
                    )
        if effective_qc_owner and hasattr(self.gateway, "user_exists"):
            if not self.gateway.user_exists(effective_qc_owner):
                return ActionResult(
                    ok=False,
                    message=(
                        f"User QC Owner {effective_qc_owner} không tồn tại trên Jira."
                    ),
                    changes=[],
                    next_actions=[],
                )

        if issue_type == "story" and not epic:
            return ActionResult(
                ok=False,
                message="Story bắt buộc gắn với một Epic.",
                missing=["epic"],
                changes=[],
                next_actions=[],
            )

        if epic:
            try:
                epic_issue = self._get_issue(epic)
            except Exception:  # noqa: BLE001
                return ActionResult(
                    ok=False,
                    message=f"Không tìm thấy Epic {epic}.",
                    changes=[],
                    next_actions=[],
                )
            epic_types = set(self.cfg.issue_types.get("epic", ["Epic"]))
            if epic_issue.project.upper() != project.upper() or (
                epic_issue.type != "epic" and epic_issue.type not in epic_types
            ):
                return ActionResult(
                    ok=False,
                    message=f"{epic} không phải là Epic của dự án {project}.",
                    changes=[],
                    next_actions=[],
                )

        if component:
            if hasattr(self.gateway, "components"):
                comps = self.gateway.components(project)
                if component not in comps:
                    comps_str = ", ".join(comps) if comps else "không có"
                    return ActionResult(
                        ok=False,
                        message=(
                            f"Chưa có Component {component} trong {project}. "
                            f"Chọn một Component có sẵn: {comps_str} hoặc "
                            "tạo mới bằng eggs_create_component."
                        ),
                        changes=[],
                        next_actions=[],
                    )

        type_names = {
            "bug": "Bug stand-alone",
            "story": "Story",
            "adhoc": "Ad-hoc Task",
            "bug_sub": "Bug sub-task",
        }
        type_display = type_names.get(issue_type, issue_type)

        if issue_type == "bug_sub":
            if parent_issue is None:
                return ActionResult(
                    ok=False,
                    message="Parent issue không hợp lệ.",
                    changes=[],
                    next_actions=[],
                )
            effective_summary = _build_bug_sub_summary(parent_issue, summary)
        else:
            effective_summary = summary.strip()

        # 11/11: without an assignee Jira falls back to the Project Lead, which
        # the dry run never showed. Default to the creator when they do this
        # kind of work (Dev for a bug/Ad-hoc, BA for a Story), otherwise ask.
        if issue_type != "bug_sub" and not effective_assignee:
            owner_role = "lead_ba" if issue_type == "story" else "dev"
            if creator and owner_role in effective_roles:
                effective_assignee = creator
            else:
                who = "BA phụ trách Story" if issue_type == "story" else "Dev xử lý"
                return ActionResult(
                    ok=False,
                    message=(
                        f"Cần chỉ định người thực hiện ({who}). Nếu bỏ trống, "
                        "Jira sẽ tự gán cho Project Lead."
                    ),
                    missing=["assignee"],
                    changes=[],
                    next_actions=[],
                )

        if dry_run:
            if issue_type == "bug_sub":
                changes = [
                    f"Parent: {parent}",
                    f"Summary: {effective_summary}",
                    f"Assignee: {effective_assignee or 'Chưa gán'}",
                    f"QC Owner: {effective_qc_owner or 'Không có'}",
                ]
                return ActionResult(
                    ok=True,
                    message=f"[Dry-run] Sẽ làm: tạo Bug sub-task cho {parent}",
                    changes=changes,
                    next_actions=[],
                )
            changes = [
                f"Loại: {type_display}",
                f"Summary: {effective_summary}",
                f"Assignee: {effective_assignee or 'Chưa gán'}",
                f"QC Owner: {effective_qc_owner or 'Không có'}",
                f"Epic: {epic or 'Không có'}",
            ]
            if related_to:
                changes.append(f"Link: Relates tới {related_to}")
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ tạo {type_display} trong {project}",
                changes=changes,
                next_actions=[],
            )

        existing_key = self._find_recently_created_issue(
            project,
            effective_summary,
            creator,
            parent_key=parent if issue_type == "bug_sub" else None,
        )
        if existing_key:
            created_key = existing_key
        else:
            if issue_type == "bug_sub":
                raw_type_name = self.cfg.issue_types.get("bug_sub", ["Bug"])[0]
                fields: dict[str, Any] = {
                    "project": {"key": project},
                    "issuetype": {"name": raw_type_name},
                    "summary": effective_summary,
                    "parent": {"key": parent},
                }
                if description:
                    fields["description"] = description
                if effective_assignee:
                    fields["assignee"] = {"name": effective_assignee}
                if priority:
                    fields["priority"] = {"name": priority}
                if effective_qc_owner and self.cfg.fields.get("qc_owner"):
                    fields[self.cfg.fields["qc_owner"]] = {"name": effective_qc_owner}

                created_key = self.gateway.create_issue(fields)
            else:
                raw_type_name = self.cfg.issue_types.get(issue_type, [type_display])[0]
                fields = {
                    "project": {"key": project},
                    "issuetype": {"name": raw_type_name},
                    "summary": effective_summary,
                }
                if description:
                    fields["description"] = description
                if effective_assignee:
                    fields["assignee"] = {"name": effective_assignee}
                if priority:
                    fields["priority"] = {"name": priority}
                if component:
                    fields["components"] = [{"name": component}]
                if epic and self.cfg.fields.get("epic_link"):
                    fields[self.cfg.fields["epic_link"]] = epic
                if effective_qc_owner and self.cfg.fields.get("qc_owner"):
                    fields[self.cfg.fields["qc_owner"]] = {"name": effective_qc_owner}

                created_key = self.gateway.create_issue(fields)

        if related_to:
            relates_link_type = self.cfg.link_types.get("relates", "Relates")
            try:
                self.gateway.link(
                    relates_link_type,
                    inward_key=created_key,
                    outward_key=related_to,
                )
            except Exception as exc:  # noqa: BLE001
                return ActionResult(
                    ok=False,
                    message=(
                        f"Đã tạo {created_key} nhưng chưa tạo được liên kết "
                        f"Relates tới {related_to}: {exc}"
                    ),
                    changes=[f"Tạo {created_key}"],
                    next_actions=[],
                )

        if issue_type == "bug_sub":
            changes = [f"Đã tạo Bug sub-task {created_key}"]
        else:
            changes = [f"Đã tạo {type_display} {created_key}"]
            if related_to:
                changes.append(f"Liên kết Relates tới {related_to}")

        return ActionResult(
            ok=True,
            message=f"Đã tạo thành công {created_key}.",
            changes=changes,
            next_actions=[],
        )

    def create_dev_task(
        self,
        project: str,
        parent: str | None,
        summary: str,
        part: str | None,
        estimate: str | None,
        description: str | None = None,
        assignee: str | None = None,
        *,
        creator: str | None = None,
        creator_roles: set[str] | None = None,
        is_lead: bool = False,
        confirm_reopen: bool = False,
        dry_run: bool = False,
    ) -> ActionResult:
        """Dev tự chia việc: tạo Dev Task dưới Story, Ad-hoc Task hoặc Bug stand-alone.

        Story: được tạo ở Open, Analyzed, Ready For Dev, Dev In Progress; ở QC TO DO,
        Test In Progress, Ready For UAT phải xác nhận (Story tự quay về Dev In
        Progress); Wait For Review, Done, Cancelled thì không. Ad-hoc Task và Bug
        stand-alone: chỉ ở DEV To Do và Dev In Progress.
        """

        def refuse(message: str, missing: list[str] | None = None) -> ActionResult:
            return ActionResult(
                ok=False,
                message=message,
                changes=[],
                next_actions=[],
                missing=missing,
            )

        allowed_roles = set(self.cfg.create_roles.get("dev_task", ["dev", "lead_ba"]))
        if not is_lead and not (set(creator_roles or []) & allowed_roles):
            return refuse(
                f"Bạn không có quyền tạo Dev Task trong dự án {project}. "
                f"Cần vai trò: {', '.join(sorted(allowed_roles))}."
            )
        if not parent:
            return refuse(
                "Dev Task cần issue cha: Story, Ad-hoc Task hoặc Bug stand-alone.",
                ["parent"],
            )
        try:
            parent_issue = self._get_issue(parent)
        except Exception:  # noqa: BLE001
            return refuse(f"Không tìm thấy issue cha {parent}.")
        if parent_issue.project.upper() != project.upper():
            return refuse(f"{parent} phải thuộc cùng dự án {project}.")
        if parent_issue.type not in ("story", "adhoc", "bug"):
            return refuse(
                f"{parent} không phải Story, Ad-hoc Task hay Bug stand-alone "
                "nên không chia Dev Task được."
            )

        status = self.cfg.status_logical(parent_issue.status) or parent_issue.status
        # Issue.status is the logical code; show people the Jira status name.
        shown = self.cfg.statuses.get(status) or parent_issue.status
        parent_issue = replace(parent_issue, status=shown)
        warning: str | None = None
        if parent_issue.type == "story":
            if status in ("open", "analyzing"):
                warning = (
                    f"Story {parent} đang {parent_issue.status}: Dev Task tạo trước "
                    "được, nhưng chỉ Start được khi BA chuyển Story sang Ready For Dev."
                )
            elif status in ("ready_for_qc", "testing", "ready_for_uat"):
                if not confirm_reopen:
                    return refuse(
                        f"Story {parent} đang {parent_issue.status}. Thêm Dev Task "
                        "sẽ đưa Story về Dev In Progress và QC phải chờ phần mới. "
                        "Nếu là lỗi thì tạo Bug con (issue_type='bug_sub'), Story "
                        "giữ nguyên. Nếu đúng là thiếu phần việc, hỏi người dùng "
                        "rồi gọi lại với confirm_reopen=true.",
                        ["confirm_reopen"],
                    )
                warning = (
                    f"Story {parent} sẽ tự quay về Dev In Progress vì có Dev Task mới."
                )
            elif status == "client_uat":
                return refuse(
                    f"Story {parent} đang chờ khách ký UAT (Wait For Review): không "
                    "thêm Dev Task. Khách báo lỗi thì Lead/BA chạy UAT Fail kèm Bug "
                    "con; khách yêu cầu thêm thì BA tạo Story mới, relates tới "
                    f"{parent}."
                )
            elif status in ("done", "cancelled"):
                return refuse(
                    f"Story {parent} đã {parent_issue.status}. Việc mới thì tạo Story "
                    f"hoặc Ad-hoc Task mới, relates tới {parent}."
                )
            elif status not in ("ready_for_dev", "in_progress"):
                return refuse(
                    f"Story {parent} đang ở trạng thái {parent_issue.status}, "
                    "không chia Dev Task được."
                )
        else:
            parent_label = (
                "Ad-hoc Task" if parent_issue.type == "adhoc" else ("Bug stand-alone")
            )
            if status in ("ready_for_qc", "testing"):
                hint = (
                    " Nếu là lỗi thì tạo Bug con (issue_type='bug_sub')."
                    if parent_issue.type == "adhoc"
                    else ""
                )
                return refuse(
                    f"{parent_label} {parent} đang {parent_issue.status}: không "
                    "thêm Dev Task khi đang QC. QC Fail để trả về Dev In Progress "
                    f"rồi chia thêm.{hint}"
                )
            if status in ("done", "cancelled"):
                return refuse(
                    f"{parent_label} {parent} đã {parent_issue.status}. Việc mới "
                    f"thì tạo issue mới, relates tới {parent}."
                )
            if status not in ("todo", "in_progress"):
                return refuse(
                    f"{parent_label} {parent} đang ở trạng thái "
                    f"{parent_issue.status}, không chia Dev Task được."
                )

        if not summary or not summary.strip():
            return refuse("Summary không được để trống.", ["summary"])

        dev_task_type = self.cfg.issue_types.get("dev_task", ["Dev Task"])[0]
        part_field = self.cfg.fields.get("part", "customfield_10701")
        options: list[str] = []
        if hasattr(self.gateway, "field_allowed_values"):
            try:
                options = self.gateway.field_allowed_values(
                    project, dev_task_type, part_field
                )
            except Exception:  # noqa: BLE001 - Jira validates on create anyway
                options = []
        if not part or not part.strip():
            shown = options or list(self.cfg.dev_task_parts)
            opts = f" Chọn: {', '.join(shown)}." if shown else ""
            return refuse(f"Dev Task cần Part.{opts}", ["part"])
        part = part.strip()
        if options:
            match = next((o for o in options if o.lower() == part.lower()), None)
            if match is None:
                return refuse(
                    f"Part '{part}' không có. Chọn: {', '.join(options)}.", ["part"]
                )
            part = match
        if not estimate or not re.match(r"^(\d+[wdhm]\s*)+$", estimate.strip()):
            return refuse("Dev Task cần Estimate dạng 2h, 1d 4h, 30m.", ["estimate"])
        estimate = estimate.strip()

        effective_assignee = assignee or creator
        if not effective_assignee:
            return refuse("Cần chỉ định người làm Dev Task.", ["assignee"])
        if hasattr(self.gateway, "user_exists") and not self.gateway.user_exists(
            effective_assignee
        ):
            return refuse(f"User {effective_assignee} không tồn tại trên Jira.")

        clean = summary.strip()
        effective_summary = clean if clean.startswith("[") else f"[{part}] {clean}"

        duplicates: list[str] = []
        try:
            for raw in self.gateway.search(
                f'parent = "{parent_issue.key}"',
                fields=["issuetype", "status", "assignee", part_field, "parent"],
            ):
                f = raw.get("fields", {})
                if (f.get("parent") or {}).get("key") != parent_issue.key:
                    continue
                if (f.get("issuetype") or {}).get("name") != dev_task_type:
                    continue
                st = self.cfg.status_logical((f.get("status") or {}).get("name", ""))
                if st in ("done", "cancelled"):
                    continue
                raw_part = f.get(part_field)
                p_val = (
                    raw_part.get("value") if isinstance(raw_part, dict) else raw_part
                )
                raw_a = f.get("assignee")
                a_val = raw_a.get("name") if isinstance(raw_a, dict) else raw_a
                if (
                    str(p_val or "").lower() == part.lower()
                    and a_val
                    and a_val.lower() == effective_assignee.lower()
                ):
                    duplicates.append(str(raw.get("key")))
        except Exception:  # noqa: BLE001 - the check is only a hint
            duplicates = []

        notes = [n for n in [warning] if n]
        if duplicates:
            notes.append(
                f"Lưu ý: {effective_assignee} đã có Dev Task {part} đang mở dưới "
                f"{parent}: {', '.join(duplicates)}."
            )
        changes = [
            f"Parent: {parent_issue.key}",
            f"Summary: {effective_summary}",
            f"Part: {part}",
            f"Estimate: {estimate}",
            f"Assignee: {effective_assignee}",
        ]
        # Dev Task kế thừa QC Owner của issue cha; người QC tự chuyển nếu cần.
        qc_field = self.cfg.fields.get("qc_owner")
        inherited_qc = parent_issue.qc_owner if qc_field else None
        if (
            inherited_qc
            and hasattr(self.gateway, "user_exists")
            and not self.gateway.user_exists(inherited_qc)
        ):
            notes.append(
                f"QC Owner {inherited_qc} của {parent_issue.key} không còn hoạt động "
                "nên Dev Task để trống QC Owner."
            )
            inherited_qc = None
        elif inherited_qc:
            changes.append(f"QC Owner: {inherited_qc} (theo {parent_issue.key})")
        elif qc_field and not parent_issue.qc_owner:
            notes.append(
                f"{parent_issue.key} chưa có QC Owner nên Dev Task để trống; khi "
                f"gán QC Owner cho {parent_issue.key} thì đồng bộ xuống bằng "
                "eggs_sync_qc_owner."
            )

        if dry_run:
            return ActionResult(
                ok=True,
                message=" ".join(
                    [f"[Dry-run] Sẽ tạo Dev Task dưới {parent_issue.key}.", *notes]
                ),
                changes=changes,
                next_actions=[],
            )

        created_key = self._find_recently_created_issue(
            project,
            effective_summary,
            creator,
            parent_key=parent_issue.key,
            assignee=effective_assignee,
        )
        if not created_key:
            fields: dict[str, Any] = {
                "project": {"key": project},
                "parent": {"key": parent_issue.key},
                "issuetype": {"name": dev_task_type},
                "summary": effective_summary,
                part_field: {"value": part},
                "assignee": {"name": effective_assignee},
                "timetracking": {"originalEstimate": estimate},
            }
            if qc_field and inherited_qc:
                fields[qc_field] = {"name": inherited_qc}
            if description:
                fields["description"] = description
            created_key = self.gateway.create_issue(fields)

        return ActionResult(
            ok=True,
            message=" ".join(
                [f"Đã tạo Dev Task {created_key} dưới {parent_issue.key}.", *notes]
            ),
            changes=[f"Đã tạo Dev Task {created_key}", *changes],
            next_actions=["schedule"],
        )

    def sync_qc_owner(
        self,
        key: str,
        *,
        user: str | None = None,
        user_roles: set[str] | None = None,
        is_lead: bool = False,
        dry_run: bool = True,
    ) -> ActionResult:
        """Đồng bộ QC Owner của issue cha xuống các Dev Task con đang mở.

        Chỉ đổi Dev Task đang trống QC Owner hoặc còn giữ QC Owner cũ của issue
        cha; Dev Task đã được chuyển cho người khác thì giữ nguyên.
        """

        def refuse(message: str) -> ActionResult:
            return ActionResult(ok=False, message=message, changes=[], next_actions=[])

        qc_field = self.cfg.fields.get("qc_owner")
        if not qc_field:
            return refuse("Thiếu cấu hình fields.qc_owner.")
        try:
            parent = self._get_issue(key)
        except Exception:  # noqa: BLE001
            return refuse(f"Không tìm thấy issue {key}.")
        if parent.type not in ("story", "adhoc", "bug"):
            return refuse(
                f"{key} không phải Story, Ad-hoc Task hay Bug stand-alone; "
                "hãy gọi với issue cha của Dev Task."
            )
        if parent.frozen:
            return refuse(f"{key} đang bị đóng băng, không đồng bộ QC Owner.")
        roles = set(user_roles or [])
        is_parent_qc = bool(
            user and parent.qc_owner and user.lower() == parent.qc_owner.lower()
        )
        if not (is_lead or is_parent_qc or roles & {"lead_ba", "qc"}):
            return refuse(
                f"Bạn không có quyền đồng bộ QC Owner của {key}. Cần là QC Owner "
                f"của {key}, Lead BA, QC hoặc Lead."
            )
        if not parent.qc_owner:
            return refuse(f"{key} chưa có QC Owner, hãy gán QC Owner cho {key} trước.")

        former: set[str] = set()
        try:
            former = set(
                qc_owner_history(
                    {"histories": self.gateway.get_changelog(key)}, self.cfg
                )
            )
        except Exception:  # noqa: BLE001 - without history only empty ones sync
            former = set()

        dev_task_type = self.cfg.issue_types.get("dev_task", ["Dev Task"])[0]
        target = parent.qc_owner
        to_update: list[tuple[str, str | None]] = []
        kept: list[tuple[str, str]] = []
        for raw in self.gateway.search(
            f'parent = "{key}"',
            fields=["issuetype", "status", "parent", "labels", qc_field],
        ):
            f = raw.get("fields", {})
            if self.cfg.frozen_label in (f.get("labels") or []):
                continue
            if (f.get("parent") or {}).get("key") not in (None, key):
                continue
            if (f.get("issuetype") or {}).get("name") != dev_task_type:
                continue
            st = self.cfg.status_logical((f.get("status") or {}).get("name", ""))
            if st in ("done", "cancelled"):
                continue
            raw_qc = f.get(qc_field)
            name = raw_qc.get("name") if isinstance(raw_qc, dict) else raw_qc
            ukey = raw_qc.get("key") if isinstance(raw_qc, dict) else raw_qc
            child = str(raw.get("key"))
            if not name:
                to_update.append((child, None))
            elif name.lower() == target.lower():
                continue
            elif name in former or (ukey and ukey in former):
                to_update.append((child, name))
            else:
                kept.append((child, name))

        changes = [
            f"{child}: QC Owner {old or '(trống)'} → {target}"
            for child, old in to_update
        ]
        notes = [
            f"Giữ nguyên {child} (QC Owner {name} đã được chuyển riêng)."
            for child, name in kept
        ]
        if not to_update:
            return ActionResult(
                ok=True,
                message=" ".join(
                    [f"Dev Task dưới {key} đã đúng QC Owner {target}.", *notes]
                ),
                changes=[],
                next_actions=[],
            )
        if dry_run:
            return ActionResult(
                ok=True,
                message=" ".join(
                    [
                        f"[Dry-run] Sẽ đổi QC Owner của {len(to_update)} Dev Task "
                        f"dưới {key} sang {target}. Hỏi người dùng xác nhận rồi gọi "
                        "lại với dry_run=false.",
                        *notes,
                    ]
                ),
                changes=changes,
                next_actions=["sync_qc_owner"],
            )
        done: list[str] = []
        failed: list[str] = []
        for child, old in to_update:
            try:
                self.gateway.update_fields(
                    child, {qc_field: {"name": target}}, notify_users=False
                )
                done.append(f"{child}: QC Owner {old or '(trống)'} → {target}")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{child}: {exc}")
        message = f"Đã đổi QC Owner của {len(done)} Dev Task dưới {key} sang {target}."
        if failed:
            message += f" Lỗi: {'; '.join(failed)}."
        return ActionResult(
            ok=not failed,
            message=" ".join([message, *notes]),
            changes=done,
            next_actions=[],
        )

    def create_component(
        self,
        project: str,
        code: str,
        name: str,
        description: str | None = None,
        *,
        creator: str | None = None,
        creator_roles: set[str] | None = None,
        is_lead: bool = False,
        bot_gateway: Any = None,
        dry_run: bool = False,
    ) -> ActionResult:
        """Tạo mới Component (Actor) cho dự án."""
        if project not in self.cfg.projects:
            return ActionResult(
                ok=False,
                message=f"Dự án {project} không có trong cấu hình.",
                changes=[],
                next_actions=[],
            )

        allowed_roles = set(getattr(self.cfg, "component_roles", ["lead_ba", "qc"]))
        effective_roles = set(creator_roles or [])
        if not is_lead and not (effective_roles & allowed_roles):
            role_names = ", ".join(sorted(allowed_roles))
            return ActionResult(
                ok=False,
                message=(
                    f"Bạn không có quyền tạo component trong dự án {project}. "
                    f"Cần vai trò: {role_names}."
                ),
                changes=[],
                next_actions=[],
            )

        if not code or not re.match(r"^[A-Z]{2,5}$", code):
            return ActionResult(
                ok=False,
                message=(
                    f"Mã Component '{code}' không hợp lệ. "
                    "Mã phải gồm 2-5 chữ cái in hoa (A-Z), ví dụ: KT, CH, KH."
                ),
                changes=[],
                next_actions=[],
            )

        if not name or not name.strip():
            return ActionResult(
                ok=False,
                message="Tên Component không được để trống.",
                changes=[],
                next_actions=[],
            )

        name = name.strip()
        full_name = f"{code} - {name.upper()}"

        existing_comps: list[str] = []
        if hasattr(self.gateway, "components"):
            existing_comps = self.gateway.components(project)
        elif hasattr(self.gateway, "get_components"):
            raw_comps = self.gateway.get_components(project)
            existing_comps = [
                c["name"] for c in raw_comps if isinstance(c, dict) and "name" in c
            ]

        comps_str = ", ".join(existing_comps) if existing_comps else "không có"
        for comp in existing_comps:
            comp_code = (
                comp.split(" - ", 1)[0].strip().upper()
                if " - " in comp
                else comp.strip().upper()
            )
            if comp_code == code:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Mã Component '{code}' đã được sử dụng bởi {comp}. "
                        f"Danh sách hiện có: {comps_str}."
                    ),
                    changes=[],
                    next_actions=[],
                )

        norm_new = _normalize_name(name)
        for comp in existing_comps:
            existing_name_part = (
                comp.split(" - ", 1)[1].strip() if " - " in comp else comp.strip()
            )
            norm_existing = _normalize_name(existing_name_part)
            if (
                norm_new
                and norm_existing
                and (
                    norm_new == norm_existing
                    or norm_new in norm_existing
                    or norm_existing in norm_new
                )
            ):
                return ActionResult(
                    ok=False,
                    message=(
                        f"Đã có Component gần giống: {comp}. "
                        "Dùng Component này, hoặc đặt tên khác "
                        "nếu thật sự là Actor mới."
                    ),
                    changes=[],
                    next_actions=[],
                )

        user = creator or "unknown"
        if dry_run:
            return ActionResult(
                ok=True,
                message=f'[Dry-run] Sẽ tạo Component "{full_name}" trong {project}.',
                changes=[
                    f'Tạo Component "{full_name}" trong {project} '
                    f"(bot eggsbot, người yêu cầu {user})"
                ],
                next_actions=[],
            )

        today_str = self._today().isoformat()
        creator_tag = f"Tạo qua /eggs bởi {user}, {today_str}."
        final_description = (
            f"{description.strip()}\n{creator_tag}"
            if description and description.strip()
            else creator_tag
        )

        # Components are created by the bot only (Administrators role); never fall
        # back to the caller's own PAT.
        gw = bot_gateway or self.bot_gateway
        if gw is None:
            return ActionResult(
                ok=False,
                message=(
                    "Không tạo được Component: server chưa có tài khoản bot "
                    "(EGGS_BOT_TOKEN). Báo Lead kiểm tra cấu hình server."
                ),
                changes=[],
                next_actions=[],
            )
        try:
            res = gw.create_component(
                project=project,
                name=full_name,
                description=final_description,
            )
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                ok=False,
                message=f"Lỗi khi tạo Component '{full_name}': {exc}",
                changes=[],
                next_actions=[],
            )

        comp_id = res.get("id", "") if isinstance(res, dict) else ""
        msg = f"Đã tạo Component '{full_name}'"
        if comp_id:
            msg += f" (id: {comp_id})"
        msg += f" trong dự án {project}."
        change_desc = f"Tạo Component {full_name}"
        if comp_id:
            change_desc += f" (id: {comp_id})"
        return ActionResult(
            ok=True,
            message=msg,
            changes=[change_desc],
            next_actions=[],
        )

    def components(self, project: str) -> str:
        """Liệt kê các Component trong dự án kèm số lượng Story đang mở."""
        return get_components_summary(self.gateway, project)

    def add_comment(
        self, key: str, text: str, *, dry_run: bool = False
    ) -> ActionResult:
        """Ghi comment vào bất kỳ issue nào người dùng xem được."""
        body = (text or "").strip()
        if not body:
            return ActionResult(
                ok=False,
                message="Nội dung comment đang trống.",
                changes=[],
                next_actions=[],
                missing=["text"],
            )
        self._get_issue(key)
        preview = body if len(body) <= 120 else body[:117] + "..."
        changes = [f'Ghi comment vào {key}: "{preview}"']
        if dry_run:
            return ActionResult(
                ok=True,
                message=f"[Dry-run] Sẽ ghi comment vào {key}.",
                changes=changes,
                next_actions=[],
            )
        self.gateway.add_comment(key, body)
        return ActionResult(
            ok=True,
            message=f"Đã ghi comment vào {key}.",
            changes=changes,
            next_actions=[],
        )

    def update_description(
        self,
        key: str,
        text: str,
        mode: str = "replace",
        *,
        caller: str | None = None,
        caller_roles: set[str] | None = None,
        is_lead: bool = False,
        dry_run: bool = False,
    ) -> ActionResult:
        """Cập nhật phần description của issue theo các chế độ replace, append, ac."""
        try:
            raw, issue = self._get_raw_and_issue(key)
        except Exception:  # noqa: BLE001
            return ActionResult(
                ok=False,
                message=f"Không tìm thấy issue {key} hoặc bạn không có quyền xem.",
                changes=[],
                next_actions=[],
            )

        mode_clean = mode.lower().strip()
        if mode_clean not in ("replace", "append", "ac"):
            return ActionResult(
                ok=False,
                message=(
                    f"Chế độ mode '{mode}' không hợp lệ. "
                    "Chọn một trong: replace, append, ac."
                ),
                changes=[],
                next_actions=[],
            )

        proj = issue.project.upper()
        roles = set(caller_roles or [])
        user = (caller or "").lower()

        if issue.type in ("story", "epic"):
            allowed = is_lead or bool(roles & {"lead_ba", "qc"})
            if not allowed:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Bạn không có quyền sửa mô tả {issue.type} {key} "
                        f"trong dự án {proj}. Cần vai trò: lead_ba hoặc qc."
                    ),
                    changes=[],
                    next_actions=[],
                )
        else:
            fields = raw.get("fields", {}) if isinstance(raw, dict) else {}
            reporter_raw = fields.get("reporter")
            reporter_name = (
                reporter_raw.get("name")
                if isinstance(reporter_raw, dict)
                else str(reporter_raw or "")
            )
            is_assignee = bool(
                user and issue.assignee and user == issue.assignee.lower()
            )
            is_reporter = bool(
                user
                and (
                    (reporter_name and user == reporter_name.lower())
                    or (issue.reported_by and user == issue.reported_by.lower())
                )
            )
            is_qc_owner = bool(
                user and issue.qc_owner and user == issue.qc_owner.lower()
            )
            is_lead_ba = "lead_ba" in roles
            allowed = is_lead or is_assignee or is_reporter or is_qc_owner or is_lead_ba
            if not allowed:
                return ActionResult(
                    ok=False,
                    message=(
                        f"Bạn không có quyền sửa mô tả {key}. "
                        "Chỉ assignee, reporter, QC Owner hoặc "
                        "lead_ba mới có quyền sửa."
                    ),
                    changes=[],
                    next_actions=[],
                )

        curr_desc = raw.get("fields", {}).get("description") or ""
        curr_norm = curr_desc.replace("\r\n", "\n")

        if mode_clean == "replace":
            new_norm = text.replace("\r\n", "\n")
        elif mode_clean == "append":
            clean_text = text.strip()
            if curr_norm.strip():
                new_norm = f"{curr_norm.rstrip()}\n\n{clean_text}"
            else:
                new_norm = clean_text
        elif mode_clean == "ac":
            new_norm = update_ac_section(curr_norm, text)

        if curr_norm == new_norm:
            return ActionResult(
                ok=True,
                message="Mô tả không đổi.",
                changes=[],
                next_actions=[],
            )

        if dry_run:
            diff_str = _make_diff_preview(curr_norm, new_norm)
            msg = f"[Dry-run] Sẽ cập nhật mô tả {key} ({mode_clean})"
            if diff_str:
                msg = f"{msg}\n{diff_str}"
            return ActionResult(
                ok=True,
                message=msg,
                changes=[f"Cập nhật mô tả {key} ({mode_clean})"],
                next_actions=[],
            )

        try:
            if hasattr(self.gateway, "update_fields"):
                self.gateway.update_fields(key, {"description": new_norm})
            elif hasattr(self.gateway, "update_issue"):
                self.gateway.update_issue(key, {"description": new_norm})
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                ok=False,
                message=f"Lỗi khi cập nhật mô tả cho {key}: {exc}",
                changes=[],
                next_actions=[],
            )

        return ActionResult(
            ok=True,
            message=f"Đã cập nhật mô tả cho {key}.",
            changes=[f"Cập nhật mô tả {key} ({mode_clean})"],
            next_actions=[],
        )


def _make_diff_preview(old_text: str, new_text: str, max_lines: int = 10) -> str:
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff = difflib.unified_diff(old_lines, new_lines, lineterm="")
    changed_lines = [
        line.rstrip("\r\n")
        for line in diff
        if (line.startswith("+") or line.startswith("-"))
        and not line.startswith("+++")
        and not line.startswith("---")
    ]
    return "\n".join(changed_lines[:max_lines])


AC_HEADING = "h2. Acceptance Criteria"
# Jira DC stores descriptions as wiki markup ("h2." heading). Stories written
# before 11/11 used the markdown "## Acceptance Criteria", which Jira shows as
# a numbered list item; both are still recognised when reading.
_AC_HEADING_RE = re.compile(
    r"^(h[1-6]\.|##)[ \t]+Acceptance Criteria\b[^\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
# A wiki section ends at the next wiki heading; nested numbered items
# ("## sub", "# b") stay inside. A legacy markdown section ends at the next
# markdown heading or wiki heading.
_WIKI_SECTION_END = re.compile(r"^h[1-6]\.[ \t]", re.MULTILINE)
_LEGACY_SECTION_END = re.compile(r"^(?:#{1,2}[ \t]|h[1-6]\.[ \t])", re.MULTILINE)


def has_ac_heading(description: str | None) -> bool:
    """True when the description has an Acceptance Criteria heading."""
    return bool(description) and bool(_AC_HEADING_RE.search(description or ""))


def update_ac_section(description: str, new_ac: str) -> str:
    """Replace or append the Acceptance Criteria section (Jira wiki markup)."""
    norm_desc = description.replace("\r\n", "\n") if description else ""
    clean_ac = new_ac.strip()
    first, _, rest = clean_ac.partition("\n")
    if _AC_HEADING_RE.match(first):
        clean_ac = rest.strip()
    ac_block = f"{AC_HEADING}\n{clean_ac}" if clean_ac else AC_HEADING

    m = _AC_HEADING_RE.search(norm_desc)
    if m:
        body_start = (
            m.end() + 1 if norm_desc[m.end() : m.end() + 1] == "\n" else m.end()
        )
        end_re = _LEGACY_SECTION_END if m.group(1) == "##" else _WIKI_SECTION_END
        end_m = end_re.search(norm_desc, body_start)
        section_end = end_m.start() if end_m else len(norm_desc)
        before = norm_desc[: m.start()]
        after = norm_desc[section_end:]
        if after:
            return f"{before}{ac_block}\n\n{after.lstrip(chr(10))}"
        return f"{before}{ac_block}\n"

    if not norm_desc.strip():
        return f"{ac_block}\n"
    return f"{norm_desc.rstrip()}\n\n{ac_block}\n"


def _normalize_name(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFD", text)
    stripped = "".join(c for c in normalized if unicodedata.category(c) != "Mn")
    stripped = stripped.casefold()
    return re.sub(r"\s+", " ", stripped).strip()


def get_components_summary(gateway: JiraGateway, project: str) -> str:
    """Liệt kê các Component trong dự án kèm số lượng Story đang mở."""
    if hasattr(gateway, "components"):
        comp_names = gateway.components(project)
    elif hasattr(gateway, "get_components"):
        comp_names = [
            c["name"]
            for c in gateway.get_components(project)
            if isinstance(c, dict) and "name" in c
        ]
    else:
        comp_names = []

    jql = f"project = {project} AND issuetype = Story AND statusCategory != Done"
    raw_issues = gateway.search(
        jql, fields=["components", "issuetype", "status", "project"]
    )

    story_counts: dict[str, int] = dict.fromkeys(comp_names, 0)
    for issue in raw_issues:
        fields = issue.get("fields", {}) if isinstance(issue, dict) else {}
        iss_proj = (
            fields.get("project", {}).get("key") or issue.get("key", "").split("-")[0]
        )
        if iss_proj and iss_proj.upper() != project.upper():
            continue
        itype = fields.get("issuetype", {}).get("name")
        if itype and itype.lower() != "story":
            continue
        status_cat = fields.get("status", {}).get("statusCategory", {}).get("key")
        status_name = fields.get("status", {}).get("name", "").lower()
        if status_cat == "done" or status_name in ("done", "closed", "cancelled"):
            continue

        issue_comps = fields.get("components", []) or []
        for c in issue_comps:
            c_name = c.get("name") if isinstance(c, dict) else str(c)
            if c_name in story_counts:
                story_counts[c_name] += 1
            else:
                story_counts[c_name] = 1

    lines = [f"Danh sách Component trong dự án {project}:"]
    if not comp_names and not story_counts:
        lines.append("- (Không có component nào)")
    else:
        all_comps = sorted(set(comp_names) | set(story_counts.keys()))
        for name in all_comps:
            count = story_counts.get(name, 0)
            lines.append(f"- {name}: {count} open Stories")
    return "\n".join(lines)
