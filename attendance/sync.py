#!/usr/bin/env python3
"""Sync Tencent Meeting attendance into a Feishu Base table.

The command is preview-only by default. Pass ``--apply`` to allow Base writes and
private attendance state updates. CLI authentication may refresh credentials;
Tencent credentials are protected by an isolated encrypted working copy.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Set, Tuple

from attendance.runtime import (
    ProtectedTMeetProfile, SyncError, command_error, configured_binary,
    prepare_environment, proxy_opener, validate_tmeet_status,
)


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))


def _iso_day(value: Any) -> str:
    text = str(value or "")
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if not match:
        raise SyncError("飞书记录中的日期格式无法识别")
    return match.group(1)


def _parse_day(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("日期必须是 YYYY-MM-DD") from exc


def _decode_text(value: Any) -> str:
    raw = str(value or "")
    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return raw
    if decoded and all(character.isprintable() for character in decoded):
        return decoded
    return raw


def _normalize_name(value: Any) -> str:
    return "".join(
        re.findall(r"[\w\u3400-\u9fff]+", str(value or "").lower(), re.UNICODE)
    )


def _cjk_chunks(value: Any) -> Set[str]:
    ignored = {"旁听", "老师", "助教"}
    return {
        chunk
        for chunk in re.findall(r"[\u3400-\u9fff]{2,}", str(value or ""))
        if chunk not in ignored
    }


def _name_score(name: str, aliases: Iterable[str]) -> float:
    target = _normalize_name(name)
    if not target:
        return 0.0
    target_cjk = _cjk_chunks(name)
    best = 0.0
    for raw_alias in aliases:
        alias = _normalize_name(raw_alias)
        if not alias:
            continue
        if target == alias:
            score = 1.0
        elif min(len(target), len(alias)) >= 2 and (target in alias or alias in target):
            score = 0.94
        elif target_cjk and any(chunk in alias for chunk in target_cjk):
            score = 0.96
        else:
            score = difflib.SequenceMatcher(a=target, b=alias).ratio()
        best = max(best, score)
    return best


def _write_private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    os.chmod(path, 0o600)


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SyncError(f"缺少配置文件：{path}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"配置文件不是有效 JSON：{path}") from exc
    if not isinstance(value, dict):
        raise SyncError("配置文件顶层必须是 JSON object")
    return value


def _run_json_command(
    argv: Sequence[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
    timeout: int = 90,
    retry_markers: Sequence[str] = (),
    retry_delays: Sequence[int] = (10, 20, 30),
) -> Dict[str, Any]:
    attempts = len(retry_delays) + 1
    for attempt in range(attempts):
        try:
            completed = subprocess.run(
                list(argv),
                env=dict(env) if env is not None else None,
                cwd=str(cwd) if cwd is not None else None,
                capture_output=True, text=True, timeout=timeout, check=False, umask=0o077,
            )
        except subprocess.TimeoutExpired:
            raise SyncError("CLI 执行超时；结果不确定，已停止且不会自动重试写入") from None
        except OSError:
            raise SyncError("CLI 无法启动，自动同步已停止") from None
        if completed.returncode == 0:
            try:
                payload = json.loads(completed.stdout)
            except json.JSONDecodeError as exc:
                raise SyncError("命令没有返回有效 JSON，自动同步已停止") from None
            if isinstance(payload, dict) and payload.get("ok") is False:
                raise command_error(json.dumps(payload.get("error", {})))
            if not isinstance(payload, dict):
                raise SyncError("命令返回的 JSON 结构不正确")
            return payload

        message = completed.stderr.strip() or completed.stdout.strip()
        if attempt < len(retry_delays) and any(marker in message for marker in retry_markers):
            time.sleep(retry_delays[attempt])
            continue
        raise command_error(message)
    raise SyncError("命令重试次数耗尽")


@dataclass
class Entity:
    key: str
    kind: str
    name: str
    aliases: Set[str]
    user_id: Optional[str]
    open_ids: Set[str]


@dataclass
class MatchResult:
    entity: Optional[Entity]
    source: str
    score: float
    display_name: str
    learned_open_id: Optional[str] = None


class IdentityResolver:
    def __init__(self, entity_configs: Sequence[Mapping[str, Any]], learned: Mapping[str, str]):
        self.entities: Dict[str, Entity] = {}
        self.by_open_id: Dict[str, Entity] = {}
        for raw in entity_configs:
            key = str(raw.get("key") or "").strip()
            kind = str(raw.get("kind") or "").strip()
            name = str(raw.get("name") or "").strip()
            if not key or kind not in {"student", "excluded"} or not name:
                raise SyncError("身份映射配置包含缺失或非法的 key/kind/name")
            user_id = str(raw.get("user_id") or "").strip() or None
            if kind == "student" and not user_id:
                raise SyncError("学员身份配置缺少用户标识")
            aliases = {str(value).strip() for value in raw.get("aliases", []) if str(value).strip()}
            aliases.add(name)
            open_ids = {str(value).strip() for value in raw.get("open_ids", []) if str(value).strip()}
            entity = Entity(key, kind, name, aliases, user_id, open_ids)
            if key in self.entities:
                raise SyncError("身份映射配置存在重复标识")
            self.entities[key] = entity

        for entity in self.entities.values():
            for open_id in entity.open_ids:
                self._bind(open_id, entity)
        for open_id, key in learned.items():
            entity = self.entities.get(str(key))
            if entity is not None:
                self._bind(str(open_id), entity)

    def _bind(self, open_id: str, entity: Entity) -> None:
        current = self.by_open_id.get(open_id)
        if current is not None and current.key != entity.key:
            raise SyncError("同一腾讯会议身份被配置给了两个不同人员")
        self.by_open_id[open_id] = entity

    @property
    def student_user_ids(self) -> Set[str]:
        return {
            entity.user_id
            for entity in self.entities.values()
            if entity.kind == "student" and entity.user_id is not None
        }

    def resolve(self, participant: Mapping[str, Any]) -> MatchResult:
        open_id = str(participant.get("open_id") or "").strip()
        display_name = _decode_text(participant.get("user_name")) or "未知成员"
        if open_id and open_id in self.by_open_id:
            return MatchResult(self.by_open_id[open_id], "open_id", 1.0, display_name)

        normalized = _normalize_name(display_name)
        scored: List[Tuple[float, Entity]] = []
        for entity in self.entities.values():
            score = _name_score(display_name, entity.aliases)
            normalized_entity_name = _normalize_name(entity.name)
            if len(normalized_entity_name) >= 2 and normalized_entity_name in normalized:
                score = max(score, 0.99)
            scored.append((score, entity))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            return MatchResult(None, "unmatched", 0.0, display_name)

        top_score, top_entity = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        contenders = [entity for score, entity in scored if top_score - score < 0.03]
        identities = {(entity.kind, entity.user_id) for entity in contenders}
        same_identity = len(identities) == 1
        all_excluded = bool(contenders) and all(entity.kind == "excluded" for entity in contenders)
        accepted = top_score >= 0.9 and (
            top_score - second_score >= 0.03 or same_identity or all_excluded
        )
        if not accepted:
            return MatchResult(None, "unmatched", top_score, display_name)
        if open_id:
            self._bind(open_id, top_entity)
        return MatchResult(
            top_entity,
            "name",
            top_score,
            display_name,
            learned_open_id=open_id or None,
        )

    def learned_mapping(self) -> Dict[str, str]:
        return {open_id: entity.key for open_id, entity in self.by_open_id.items()}


@dataclass
class RosterRow:
    record_id: str
    user_id: str
    name: str
    phone: str
    date: str
    attended: bool


@dataclass
class Session:
    date: str
    raw: Dict[str, Any]


@dataclass
class SessionPlan:
    date: str
    status: str
    action: str
    participant_count: int = 0
    attended_count: int = 0
    excluded_count: int = 0
    unmatched_names: Optional[List[str]] = None
    desired_attendance: Optional[Dict[str, bool]] = None
    existing_rows: Optional[List[RosterRow]] = None
    changed_user_ids: Optional[List[str]] = None
    note: str = ""

    def public_dict(self, name_by_user_id: Mapping[str, str]) -> Dict[str, Any]:
        changed_user_ids = self.changed_user_ids or []
        return {
            "date": self.date,
            "status": self.status,
            "action": self.action,
            "participant_count": self.participant_count,
            "student_attended_count": self.attended_count,
            "excluded_count": self.excluded_count,
            "unmatched_member_count": len(self.unmatched_names or []),
            "changed_student_count": len(changed_user_ids),
            "note": self.note,
        }


class TMeetClient:
    def __init__(self, config: Mapping[str, Any], state_dir=Path("state/attendance_sync.nosync")):
        self.binary = configured_binary(str(config.get("binary") or ""), "腾讯会议")
        self.meeting_code = str(config.get("meeting_code") or "").replace(" ", "")
        self.subject_contains = str(config.get("subject_contains") or "").strip()
        if not re.fullmatch(r"\d{9,11}", self.meeting_code):
            raise SyncError("meeting_code 配置无效")
        self.env = os.environ.copy()
        self.env.update(
            {
                "TMEET_CLI_CONFIG_DIR": str(config.get("config_dir") or ""),
                "TMEET_CLI_DATA_DIR": str(config.get("data_dir") or ""),
            }
        )
        if not self.env["TMEET_CLI_CONFIG_DIR"] or not self.env["TMEET_CLI_DATA_DIR"]:
            raise SyncError("腾讯会议 profile 目录配置不完整")
        self.profile = ProtectedTMeetProfile(config, state_dir)

    def _run(self, *args: str) -> Dict[str, Any]:
        with self.profile.protect(self.env) as env:
            return _run_json_command([self.binary, *args], env=env)

    def auth_status(self) -> None:
        with self.profile.protect(self.env) as env:
            try:
                completed = subprocess.run(
                    [self.binary, "auth", "status"], env=env, capture_output=True,
                    text=True, timeout=30, check=False, umask=0o077,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise SyncError("腾讯会议状态检查失败；原凭据保留，自动同步已停止") from None
            validate_tmeet_status(completed)

    def _query_ended_window(self, window_start: dt.date, window_end: dt.date) -> List[Dict[str, Any]]:
        matched: List[Dict[str, Any]] = []
        page_token = ""
        for _ in range(5):
            argv = [
                "meeting",
                "list-ended",
                "--start",
                f"{window_start.isoformat()}T00:00:00+08:00",
                "--end",
                f"{window_end.isoformat()}T00:00:00+08:00",
                "--page-size",
                "30",
                "--compact",
            ]
            if page_token:
                argv.extend(["--page-token", page_token])
            payload = self._run(*argv)
            data = payload.get("data", payload)
            meetings = data.get("meeting_info_list") or data.get("meetings") or []
            for meeting in meetings:
                if str(meeting.get("meeting_code") or "") != self.meeting_code:
                    continue
                if self.subject_contains and self.subject_contains not in str(meeting.get("subject") or ""):
                    continue
                sub_id = str(meeting.get("sub_meeting_id") or "")
                start_time = str(meeting.get("start_time") or "")
                if not sub_id or not start_time:
                    continue
                matched.append(dict(meeting))
            page_token = str(data.get("next_page_token") or "")
            if not data.get("has_more") and not page_token:
                break
        else:
            raise SyncError("腾讯会议历史列表超过 5 页，自动同步已停止")
        return matched

    def list_ended(self, start_date: dt.date, end_date: dt.date) -> List[Session]:
        if end_date < start_date:
            raise SyncError("结束日期不能早于开始日期")
        sessions_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if start_date == end_date:
            target_day = start_date.isoformat()
            for meeting in self._query_ended_window(start_date, start_date + dt.timedelta(days=1)):
                sub_id = str(meeting["sub_meeting_id"])
                scheduled_date = _iso_day(meeting["start_time"])
                if scheduled_date <= target_day:
                    sessions_by_key[(target_day, sub_id)] = dict(meeting)
        else:
            cursor = start_date
            while cursor <= end_date:
                window_end = min(cursor + dt.timedelta(days=80), end_date + dt.timedelta(days=1))
                for meeting in self._query_ended_window(cursor, window_end):
                    sub_id = str(meeting["sub_meeting_id"])
                    scheduled_date = _iso_day(meeting["start_time"])
                    if start_date.isoformat() <= scheduled_date <= end_date.isoformat():
                        sessions_by_key[(scheduled_date, sub_id)] = dict(meeting)
                cursor = window_end

            matched_dates = {date for date, _ in sessions_by_key}
            day = start_date
            while day <= end_date:
                day_iso = day.isoformat()
                if day.weekday() == 6 and day_iso not in matched_dates:
                    for meeting in self._query_ended_window(day, day + dt.timedelta(days=1)):
                        sub_id = str(meeting["sub_meeting_id"])
                        scheduled_date = _iso_day(meeting["start_time"])
                        if scheduled_date < day_iso:
                            sessions_by_key[(day_iso, sub_id)] = dict(meeting)
                day += dt.timedelta(days=1)

        sessions = [Session(date, meeting) for (date, _), meeting in sessions_by_key.items()]
        sessions.sort(key=lambda session: (session.date, str(session.raw.get("sub_meeting_id") or "")))
        return sessions

    def export_report(
        self,
        session: Session,
        *,
        cache_path: Optional[Path],
        allow_cache_write: bool,
        force_refresh: bool,
    ) -> Dict[str, Any]:
        if cache_path is not None and cache_path.exists() and not force_refresh:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and "report" in cached:
                if cached.get("session_date") != session.date:
                    raise SyncError(f"{session.date} 的缓存元数据日期不匹配")
                report = cached.get("report")
            else:
                report = cached
            if not isinstance(report, dict):
                raise SyncError(f"{session.date} 的缓存报告结构不正确")
            self._validate_report(session, report)
            return report

        start = f"{session.date}T00:00:00+08:00"
        end = f"{session.date}T23:59:59+08:00"
        submitted = self._run(
            "report",
            "participants-export",
            "--meeting-id",
            str(session.raw.get("meeting_id") or ""),
            "--sub-meeting-id",
            str(session.raw.get("sub_meeting_id") or ""),
            "--start",
            start,
            "--end",
            end,
            "--file-type",
            "json",
        )
        job_id = submitted.get("data", {}).get("job_id") or submitted.get("job_id")
        if not job_id:
            raise SyncError(f"{session.date} 的参会明细导出没有返回任务标识")
        job: Dict[str, Any] = {}
        for _ in range(24):
            status_payload = self._run("report", "job-result", "--job-id", str(job_id))
            job = status_payload.get("data", status_payload)
            if job.get("status") == "成功":
                break
            if job.get("status") != "处理中":
                raise SyncError(f"{session.date} 的参会明细导出失败")
            time.sleep(5)
        else:
            raise SyncError(f"{session.date} 的参会明细导出超过 2 分钟")
        url = str(job.get("url") or "")
        if not url:
            raise SyncError(f"{session.date} 的参会明细下载地址缺失")
        try:
            with proxy_opener(self.env).open(url, timeout=60) as response:
                raw = response.read()
            report = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise SyncError(f"{session.date} 的参会明细下载或解析失败") from exc
        if not isinstance(report, dict):
            raise SyncError(f"{session.date} 的参会明细结构不正确")
        self._validate_report(session, report)
        if cache_path is not None and allow_cache_write:
            _write_private_json(
                cache_path,
                {"cache_version": 1, "session_date": session.date, "report": report},
            )
        return report

    def _validate_report(self, session: Session, report: Mapping[str, Any]) -> None:
        if str(report.get("meeting_code") or "") != self.meeting_code:
            raise SyncError(f"{session.date} 的缓存报告会议号不匹配")
        participants = report.get("participants", [])
        if not isinstance(participants, list):
            raise SyncError(f"{session.date} 的参会人列表结构不正确")
        timestamps: List[int] = []
        for participant in participants:
            participant_dates: List[str] = []
            for key in ("first_join_time", "last_left_time"):
                try:
                    ts = int(participant.get(key))
                except (TypeError, ValueError):
                    continue
                if ts <= 0:
                    continue
                timestamps.append(ts)
                participant_dates.append(dt.datetime.fromtimestamp(ts, SHANGHAI_TZ).date().isoformat())
            if participant_dates and not (min(participant_dates) <= session.date <= max(participant_dates)):
                raise SyncError(f"{session.date} 的参会报告包含非当日参会记录")
        if timestamps:
            latest_date = dt.datetime.fromtimestamp(max(timestamps), SHANGHAI_TZ).date().isoformat()
            if latest_date != session.date:
                raise SyncError(f"{session.date} 的缓存报告参会时间不匹配")


class LarkBaseClient:
    def __init__(self, config: Mapping[str, Any]):
        self.binary = configured_binary(str(config.get("binary") or ""), "飞书")
        self.base_token = str(config.get("base_token") or "")
        self.table_id = str(config.get("table_id") or "")
        self.identity = str(config.get("identity") or "user")
        self.fields = dict(config.get("fields") or {})
        required = {"user_id", "date", "attended", "activity", "name", "phone"}
        if not self.base_token or not self.table_id or required - set(self.fields):
            raise SyncError("飞书 Base 配置不完整")
        self.env = os.environ.copy()
        self.env.update(
            {
                "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
                "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
            }
        )

    def _run(self, *args: str, cwd: Optional[Path] = None) -> Dict[str, Any]:
        return _run_json_command(
            [self.binary, *args],
            env=self.env,
            cwd=cwd,
        )

    def auth_status(self) -> None:
        for attempt in range(2):
            payload = self._run("auth", "status", "--json", "--verify")
            payload = payload.get("data", payload)
            user = payload.get("identities", {}).get("user", {})
            if payload.get("identity") != "user" or user.get("verified") is not True:
                break
            if user.get("status") == "ready":
                return
            # Verification can refresh credentials while reporting the pre-refresh
            # status. Recheck once; never accept needs_refresh as ready.
            if attempt == 0 and user.get("status") == "needs_refresh":
                continue
            break
        raise SyncError("飞书用户授权未通过验证；机器人身份不能替代用户登录")

    def validate_schema(self, activity_type: str) -> None:
        payload = self._run(
            "base",
            "+field-list",
            "--base-token",
            self.base_token,
            "--table-id",
            self.table_id,
            "--format",
            "json",
            "--as",
            self.identity,
        )
        field_rows = payload.get("data", {}).get("fields") or []
        by_name = {str(field.get("name")): field for field in field_rows}
        expected_types = {
            self.fields["user_id"]: "text",
            self.fields["date"]: "datetime",
            self.fields["attended"]: "checkbox",
            self.fields["activity"]: "select",
            self.fields["name"]: "text",
            self.fields["phone"]: "text",
        }
        for name, expected_type in expected_types.items():
            field = by_name.get(name)
            if field is None or field.get("type") != expected_type:
                raise SyncError(f"飞书字段 {name} 缺失或类型不是 {expected_type}")
        options = {str(option.get("name")) for option in by_name[self.fields["activity"]].get("options", [])}
        if activity_type not in options:
            raise SyncError(f"活动形式中没有选项：{activity_type}")

    def _record_list(
        self,
        *,
        filter_json: Mapping[str, Any],
        sort_json: Optional[Sequence[Mapping[str, Any]]] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        argv = [
            "base",
            "+record-list",
            "--base-token",
            self.base_token,
            "--table-id",
            self.table_id,
            "--filter-json",
            json.dumps(filter_json, ensure_ascii=False, separators=(",", ":")),
        ]
        if sort_json is not None:
            argv.extend(["--sort-json", json.dumps(sort_json, ensure_ascii=False, separators=(",", ":"))])
        for name in self.fields.values():
            argv.extend(["--field-id", name])
        argv.extend(["--limit", str(limit), "--format", "json", "--as", self.identity])
        return self._run(*argv).get("data", {})

    def _parse_rows(self, data: Mapping[str, Any]) -> List[RosterRow]:
        fields = list(data.get("fields") or [])
        values = list(data.get("data") or [])
        record_ids = list(data.get("record_id_list") or [])
        rows: List[RosterRow] = []
        for record_id, row_values in zip(record_ids, values):
            row = dict(zip(fields, row_values))
            rows.append(
                RosterRow(
                    record_id=str(record_id),
                    user_id=str(row.get(self.fields["user_id"]) or "").strip(),
                    name=str(row.get(self.fields["name"]) or "").strip(),
                    phone=str(row.get(self.fields["phone"]) or "").strip(),
                    date=_iso_day(row.get(self.fields["date"])),
                    attended=bool(row.get(self.fields["attended"])),
                )
            )
        return rows

    def latest_roster(self, activity_type: str) -> Tuple[str, List[RosterRow]]:
        filter_json = {
            "logic": "and",
            "conditions": [[self.fields["activity"], "==", [activity_type]]],
        }
        data = self._record_list(
            filter_json=filter_json,
            sort_json=[{"field": self.fields["date"], "desc": True}],
            limit=200,
        )
        rows = self._parse_rows(data)
        if not rows:
            raise SyncError("飞书考勤表里没有可作为学员名单的历史主课")
        latest_date = rows[0].date
        roster = [row for row in rows if row.date == latest_date]
        if data.get("has_more") and len(roster) == len(rows):
            raise SyncError("最新一场主课的学员数超过 200，无法安全确定完整名单")
        self._validate_unique_roster(roster)
        return latest_date, roster

    def records_for_date(self, date: str, activity_type: str) -> List[RosterRow]:
        filter_json = {
            "logic": "and",
            "conditions": [
                [self.fields["date"], "==", f"ExactDate({date})"],
                [self.fields["activity"], "==", [activity_type]],
            ],
        }
        data = self._record_list(filter_json=filter_json, limit=200)
        if data.get("has_more"):
            raise SyncError(f"{date} 的飞书记录超过 200，自动同步已停止")
        return self._parse_rows(data)

    @staticmethod
    def _validate_unique_roster(rows: Sequence[RosterRow]) -> None:
        user_ids = [row.user_id for row in rows]
        if any(not value for value in user_ids):
            raise SyncError("学员名单里存在空用户ID")
        if len(user_ids) != len(set(user_ids)):
            raise SyncError("学员名单里存在重复用户ID")

    def batch_create(
        self,
        date: str,
        activity_type: str,
        roster: Sequence[RosterRow],
        desired: Mapping[str, bool],
    ) -> List[str]:
        field_order = [
            self.fields["user_id"],
            self.fields["date"],
            self.fields["attended"],
            self.fields["activity"],
            self.fields["name"],
            self.fields["phone"],
        ]
        rows = [
            [
                row.user_id,
                f"{date} 00:00:00",
                bool(desired[row.user_id]),
                activity_type,
                row.name,
                row.phone,
            ]
            for row in roster
        ]
        payload = {"fields": field_order, "rows": rows}
        response = self._run_payload("+record-batch-create", payload)
        data = response.get("data", response)
        return [str(value) for value in data.get("record_id_list", [])]

    def batch_update_attendance(
        self,
        rows: Sequence[RosterRow],
        desired: Mapping[str, bool],
    ) -> List[Dict[str, Any]]:
        by_value: Dict[bool, List[str]] = {True: [], False: []}
        previous_by_record_id: Dict[str, bool] = {}
        for row in rows:
            target = bool(desired[row.user_id])
            if row.attended != target:
                by_value[target].append(row.record_id)
                previous_by_record_id[row.record_id] = row.attended
        changes: List[Dict[str, Any]] = []
        for value in (True, False):
            record_ids = by_value[value]
            if not record_ids:
                continue
            payload = {
                "record_id_list": record_ids,
                "patch": {self.fields["attended"]: value},
            }
            self._run_payload("+record-batch-update", payload)
            changes.extend(
                {
                    "record_id": record_id,
                    "previous": previous_by_record_id[record_id],
                    "current": value,
                }
                for record_id in record_ids
            )
        return changes

    def _run_payload(self, command: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="attendance-lark-") as temporary_dir:
            directory = Path(temporary_dir)
            payload_path = directory / "payload.json"
            payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            return self._run(
                "base",
                command,
                "--base-token",
                self.base_token,
                "--table-id",
                self.table_id,
                "--json",
                "@payload.json",
                "--format",
                "json",
                "--as",
                self.identity,
                cwd=directory,
            )


class AttendanceSync:
    VERIFY_RETRY_DELAYS: Tuple[int, ...] = (2, 4, 8)

    def __init__(self, config: Mapping[str, Any], *, apply: bool, force_refresh: bool):
        self.config = config
        self.apply = apply
        self.force_refresh = force_refresh
        self.activity_type = str(config.get("activity_type") or "主课")
        self.state_dir = Path(str(config.get("state_dir") or "state/attendance_sync.nosync")).expanduser()
        if not self.state_dir.is_absolute():
            self.state_dir = (Path.cwd() / self.state_dir).resolve()
        self.learned_path = self.state_dir / "identity_map.json"
        learned = self._load_learned()
        self.resolver = IdentityResolver(config.get("entities") or [], learned)
        self.tmeet = TMeetClient(config.get("tmeet") or {}, self.state_dir)
        self.lark = LarkBaseClient(config.get("feishu") or {})
        thresholds = config.get("thresholds") or {}
        self.min_participants = int(thresholds.get("min_participants", 10))
        self.min_student_attendees = int(thresholds.get("min_student_attendees", 5))

    def _load_learned(self) -> Dict[str, str]:
        if not self.learned_path.exists():
            return {}
        try:
            value = json.loads(self.learned_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SyncError("私有身份映射状态损坏") from exc
        if not isinstance(value, dict):
            raise SyncError("私有身份映射状态格式不正确")
        return {str(key): str(item) for key, item in value.items()}

    def preflight(self) -> None:
        env = prepare_environment(self.config.get("network"))
        self.tmeet.env = dict(env)
        self.lark.env = dict(env)

    def run(self, start_date: dt.date, end_date: dt.date) -> Dict[str, Any]:
        self.preflight()
        self.tmeet.auth_status()
        self.lark.auth_status()
        self.lark.validate_schema(self.activity_type)
        roster_date, roster = self.lark.latest_roster(self.activity_type)
        roster_ids = {row.user_id for row in roster}
        configured_ids = self.resolver.student_user_ids
        if roster_ids != configured_ids:
            missing = len(roster_ids - configured_ids)
            stale = len(configured_ids - roster_ids)
            raise SyncError(
                f"飞书最新学员名单与私有身份映射不一致（新增 {missing}，已移出 {stale}），请先人工核对"
            )
        name_by_user_id = {row.user_id: row.name for row in roster}

        sessions = self.tmeet.list_ended(start_date, end_date)
        sessions_by_date: Dict[str, List[Session]] = {}
        for session in sessions:
            sessions_by_date.setdefault(session.date, []).append(session)

        target_dates = [
            (start_date + dt.timedelta(days=offset)).isoformat()
            for offset in range((end_date - start_date).days + 1)
        ]
        plans: List[SessionPlan] = []
        for target_date in target_dates:
            candidates = sessions_by_date.get(target_date, [])
            if len(candidates) > 1:
                plans.append(
                    SessionPlan(
                        target_date,
                        "needs_review",
                        "stop",
                        note="同一天找到多场同会议号的已结束会议",
                    )
                )
                continue
            if not candidates:
                if start_date == end_date or dt.date.fromisoformat(target_date).weekday() == 6:
                    plans.append(
                        SessionPlan(target_date, "no_ended_meeting", "skip", note="没有找到已结束的目标会议")
                    )
                continue
            plan = self._plan_session(candidates[0], roster)
            plans.append(plan)

        blocking = [plan for plan in plans if plan.status == "needs_review"]
        if self.apply and blocking:
            raise SyncError("存在需要人工复核的场次，本轮没有写入飞书")

        applied_dates: List[str] = []
        private_changes: List[Dict[str, Any]] = []
        run_id = dt.datetime.now(SHANGHAI_TZ).strftime("%Y%m%d-%H%M%S")
        pending_path = self.state_dir / "pending" / f"{run_id}.json"

        def persist_journal(status: str, verified_dates: Sequence[str]) -> None:
            _write_private_json(
                pending_path,
                {
                    "status": status,
                    "range": {"start": start_date.isoformat(), "end": end_date.isoformat()},
                    "changes": private_changes,
                    "verified_dates": list(verified_dates),
                },
            )

        if self.apply:
            persist_journal("in_progress", applied_dates)
            for plan in plans:
                if plan.action == "create":
                    created_record_ids = self.lark.batch_create(
                        plan.date,
                        self.activity_type,
                        roster,
                        plan.desired_attendance or {},
                    )
                    private_changes.append(
                        {
                            "date": plan.date,
                            "action": "create",
                            "record_ids": created_record_ids,
                        }
                    )
                    persist_journal("in_progress", applied_dates)
                    self._verify(plan, roster)
                    applied_dates.append(plan.date)
                    persist_journal("in_progress", applied_dates)
                    time.sleep(1)
                elif plan.action == "update":
                    updated_records = self.lark.batch_update_attendance(
                        plan.existing_rows or [],
                        plan.desired_attendance or {},
                    )
                    private_changes.append(
                        {
                            "date": plan.date,
                            "action": "update",
                            "records": updated_records,
                        }
                    )
                    persist_journal("in_progress", applied_dates)
                    self._verify(plan, roster)
                    applied_dates.append(plan.date)
                    persist_journal("in_progress", applied_dates)
                    time.sleep(1)
            _write_private_json(self.learned_path, self.resolver.learned_mapping())

        result = {
            "ok": True,
            "mode": "apply" if self.apply else "preview",
            "roster_source_date": roster_date,
            "roster_count": len(roster),
            "range": {"start": start_date.isoformat(), "end": end_date.isoformat()},
            "plans": [plan.public_dict(name_by_user_id) for plan in plans],
            "applied_dates": applied_dates,
        }
        if self.apply:
            persist_journal("complete", applied_dates)
            completed_path = self.state_dir / "runs" / f"{run_id}.json"
            completed_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            pending_path.replace(completed_path)
            os.chmod(completed_path, 0o600)
        return result

    def _plan_session(self, session: Session, roster: Sequence[RosterRow]) -> SessionPlan:
        cache_path = self.state_dir / "reports" / f"{session.date}.json"
        report = self.tmeet.export_report(
            session,
            cache_path=cache_path,
            allow_cache_write=self.apply,
            force_refresh=self.force_refresh,
        )
        participants = report.get("participants") or []
        participant_count = len(participants)
        if participant_count == 0:
            return SessionPlan(
                session.date,
                "not_held",
                "skip",
                participant_count=0,
                note="已结束的周期场次没有任何参会者，不写考勤",
            )

        attended_ids: Set[str] = set()
        excluded_count = 0
        unmatched: List[str] = []
        for participant in participants:
            match = self.resolver.resolve(participant)
            if match.entity is None:
                unmatched.append(match.display_name)
            elif match.entity.kind == "student" and match.entity.user_id:
                attended_ids.add(match.entity.user_id)
            else:
                excluded_count += 1
        if unmatched:
            return SessionPlan(
                session.date,
                "needs_review",
                "stop",
                participant_count=participant_count,
                attended_count=len(attended_ids),
                excluded_count=excluded_count,
                unmatched_names=sorted(set(unmatched)),
                note="存在未能安全判断为学员或工作人员的参会者",
            )
        if participant_count < self.min_participants or len(attended_ids) < self.min_student_attendees:
            return SessionPlan(
                session.date,
                "needs_review",
                "stop",
                participant_count=participant_count,
                attended_count=len(attended_ids),
                excluded_count=excluded_count,
                note="参会规模低于真实开课阈值，可能只是测试或误入",
            )

        desired = {row.user_id: row.user_id in attended_ids for row in roster}
        existing = self.lark.records_for_date(session.date, self.activity_type)
        if not existing:
            return SessionPlan(
                session.date,
                "ready",
                "create",
                participant_count=participant_count,
                attended_count=len(attended_ids),
                excluded_count=excluded_count,
                desired_attendance=desired,
                existing_rows=[],
                changed_user_ids=sorted(desired),
            )

        existing_by_user_id = {row.user_id: row for row in existing}
        if len(existing_by_user_id) != len(existing):
            return SessionPlan(
                session.date,
                "needs_review",
                "stop",
                participant_count=participant_count,
                attended_count=len(attended_ids),
                excluded_count=excluded_count,
                note="飞书当天记录存在重复用户ID",
            )
        roster_ids = {row.user_id for row in roster}
        if set(existing_by_user_id) != roster_ids:
            return SessionPlan(
                session.date,
                "needs_review",
                "stop",
                participant_count=participant_count,
                attended_count=len(attended_ids),
                excluded_count=excluded_count,
                note="飞书当天记录不是完整的当前学员名单",
            )
        changed = sorted(
            user_id
            for user_id, row in existing_by_user_id.items()
            if row.attended != desired[user_id]
        )
        action = "update" if changed else "noop"
        status = "ready" if changed else "already_synced"
        return SessionPlan(
            session.date,
            status,
            action,
            participant_count=participant_count,
            attended_count=len(attended_ids),
            excluded_count=excluded_count,
            desired_attendance=desired,
            existing_rows=existing,
            changed_user_ids=changed,
        )

    def _verify(self, plan: SessionPlan, roster: Sequence[RosterRow]) -> None:
        """Read back written records with short read-only retries for eventual visibility."""
        roster_ids = {row.user_id for row in roster}
        desired = plan.desired_attendance or {}
        delays = tuple(self.VERIFY_RETRY_DELAYS)

        for attempt in range(len(delays) + 1):
            rows = self.lark.records_for_date(plan.date, self.activity_type)
            by_user_id = {row.user_id: row for row in rows}
            duplicates = len(rows) - len(by_user_id)
            missing = len(roster_ids - set(by_user_id))
            extra = len(set(by_user_id) - roster_ids)

            def count_error() -> SyncError:
                return SyncError(
                    f"{plan.date} 写入后回读记录数或学员集合不一致"
                    f"（回读 {len(rows)} 条，唯一 {len(by_user_id)} 人，"
                    f"缺失 {missing}，名单外 {extra}，重复 {duplicates}）"
                )

            if duplicates or extra:
                raise count_error()
            if len(rows) == len(roster) and not missing:
                mismatches = [
                    user_id
                    for user_id, row in by_user_id.items()
                    if row.attended != bool(desired.get(user_id))
                ]
                if not mismatches:
                    return
                if attempt == len(delays):
                    raise SyncError(f"{plan.date} 写入后仍有 {len(mismatches)} 条考勤值不一致")
            elif attempt == len(delays):
                raise count_error()
            time.sleep(delays[attempt])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将腾讯会议主课参会情况同步到飞书 Base（默认只预览）"
    )
    parser.add_argument(
        "--config",
        default="config/attendance_sync.json",
        help="私有配置文件路径（默认 config/attendance_sync.json）",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--date", type=_parse_day, help="只处理指定日期，格式 YYYY-MM-DD")
    scope.add_argument("--backfill-since", type=_parse_day, help="从指定日期开始补历史考勤")
    parser.add_argument("--until", type=_parse_day, help="历史补录截止日期，默认今天")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="执行飞书写入并保存私有状态")
    mode.add_argument("--dry-run", action="store_true", help="显式只预览（默认行为）")
    parser.add_argument(
        "--refresh-reports",
        action="store_true",
        help="忽略私有报告缓存并重新从腾讯会议导出",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    today = dt.datetime.now(SHANGHAI_TZ).date()
    if args.date:
        start_date = end_date = args.date
    elif args.backfill_since:
        start_date = args.backfill_since
        end_date = args.until or today
    else:
        start_date = end_date = today
    if end_date < start_date:
        parser.error("--until 不能早于开始日期")

    try:
        config = _load_json(Path(args.config).expanduser())
        sync = AttendanceSync(config, apply=bool(args.apply), force_refresh=bool(args.refresh_reports))
        result = sync.run(start_date, end_date)
    except SyncError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "error": "本地处理出现异常，已停止；诊断详情未公开以保护私密信息"}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
