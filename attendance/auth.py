"""Use the exact course CLI paths and network policy for auth diagnostics/login."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

from attendance.runtime import SyncError, command_error, private_write, validate_tmeet_status
from attendance.sync import AttendanceSync, _load_json


def check(sync):
    sync.tmeet.profile.require_reviewed_state()
    sync.preflight()
    sync.lark.auth_status()
    try:
        sync.tmeet.profile.identity(sync.tmeet.profile.config_dir, sync.tmeet.profile.data_dir)
    except SyncError:
        return {"ok": False, "network": "ready", "feishu_user": "verified", "tmeet": "authorization_required"}
    sync.tmeet.auth_status()
    return {"ok": True, "network": "ready", "feishu_user": "verified", "tmeet": "verified"}


def login_tmeet(sync, config_path):
    sync.preflight()
    sync.lark.auth_status()
    env = dict(sync.tmeet.env, TMEET_AGENT="Codex", TMEET_MODEL="GPT-6")
    with sync.tmeet.profile.protect(env, login=True) as protected_env:
        process = subprocess.Popen(
            [sync.tmeet.binary, "auth", "login", "--no-browser"], env=protected_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, umask=0o077,
        )
        output = []
        try:
            # Tencent's login process has its own 300-second expiry. Keep this
            # foreground process alive so the same flow can receive its result.
            for line in process.stdout:
                output.append(line)
                for url in re.findall(r"https://[^\s<>\"']+", line):
                    parsed = urllib.parse.urlsplit(url)
                    if parsed.hostname == "meeting.tencent.com" and parsed.path == "/marketplace/tencentmeeting-cli-auth.html":
                        # Only the intended user-facing authorization link may be displayed.
                        wait_until = (datetime.now().astimezone() + timedelta(minutes=5)).isoformat(timespec="seconds")
                        print(json.dumps({"event": "authorization_required", "url": url,
                                          "wait_until": wait_until}, ensure_ascii=False), flush=True)
            process.wait(timeout=10)
        except BaseException:
            process.terminate()
            process.wait(timeout=10)
            raise
        if process.returncode:
            raise command_error("".join(output))
        status = subprocess.run(
            [sync.tmeet.binary, "auth", "status"], env=protected_env,
            capture_output=True, text=True, timeout=30, umask=0o077,
        )
        validate_tmeet_status(status)
        identity = sync.tmeet.profile.identity(
            Path(protected_env["TMEET_CLI_CONFIG_DIR"]), Path(protected_env["TMEET_CLI_DATA_DIR"]),
        )
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        # Existing encrypted-file locks are provenance checks, not a reason to
        # pick an account automatically. The user must authorize the original account.
        legacy_locks = list(sync.tmeet.profile.data_dir.glob("*.enc.lock"))
        if not sync.tmeet.profile.expected_hash and legacy_locks:
            if not (sync.tmeet.profile.data_dir / (identity + ".enc.lock")).exists():
                raise SyncError("本次授权身份不在该专用账号历史记录中，未保存；需要核对原账号")
    if not sync.tmeet.profile.expected_hash:
        config = _load_json(config_path)
        config["tmeet"]["expected_account_sha256"] = fingerprint
        private_write(config_path, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
    return {"ok": True, "tmeet": "verified", "credential_protection": "enabled"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="考勤专用认证入口；不使用 PATH 中的其他 CLI")
    parser.add_argument("action", choices=("check", "login-tmeet"))
    parser.add_argument("--config", default="config/attendance_sync.json")
    args = parser.parse_args(argv)
    try:
        path = Path(args.config).expanduser()
        sync = AttendanceSync(_load_json(path), apply=False, force_refresh=False)
        result = check(sync) if args.action == "check" else login_tmeet(sync, path)
    except SyncError as exc:
        result = {"ok": False, "error": str(exc)}
    except (Exception, KeyboardInterrupt):
        result = {"ok": False, "error": "认证流程未完成，原凭据保留；诊断详情未公开"}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
