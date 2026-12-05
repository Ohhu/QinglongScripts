#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cron: */2 * * * *
new Env('OCI A1 原地升配')

每轮只检查一台现有的 VM.Standard.A1.Flex，仅在原 AD/FD 有货时申请 4 OCPU、24 GB。
不会创建、删除、手动停止实例或更换容错域。容量报告不是预留；受理不等于完成。
青龙每 2 分钟尝试启动任务。check 只跑一轮。apply 启动时错峰 0-5 秒，缺容量时在
上一轮结束后随机等 3-6 秒再开始下一轮。同一实例同时只运行一个轮询进程。

青龙部署：
  1. 依赖管理 → Python3 → 安装 oci（Oracle 官方 Python SDK 2.x）。
  2. 将 OCI API 签名配置和私钥只读挂入容器，不要放到订阅仓库。配置示例：
       [DEFAULT]
       user=<用户 OCID>
       tenancy=<租户 OCID>
       fingerprint=<API 签名公钥指纹>
       region=ap-tokyo-1
       key_file=/ql/data/config/oci/api_key.pem
     私钥只允许任务用户读取（如 chmod 600）；不要使用 Oracle Auth Token。
     身份须能读取目标实例、在根区间生成容量报告；只有实际升配才需要更新实例权限。
  3. 在青龙环境变量中填写下列值，标签为「OCI A1 原地升配」。先手动运行一次 check。

  OCI_INSTANCE_ID     必填：现有实例的完整 OCID，不是机器名或公网 IP。
  OCI_CONFIG_FILE     配置文件路径，默认 /ql/data/config/oci/config。
  OCI_CONFIG_PROFILE  配置段名，默认 DEFAULT；region 必须是实例所在区域。
  OCI_RESIZE_MODE     默认 check：仅查容量。apply 才能提交升配。
  OCI_RESIZE_ACK      apply 必填：ACCEPT_COST_AND_REBOOT。4+24 整月运行超出目前 A1
                      免费额度，升配可能会重启；此值不是 Oracle 凭据。
  OCI_RESIZE_STATE_DIR  默认 /ql/data/oci-a1-resize。提交标记、累计次数与通知回执都保存在此持久卷。
  OCI_RESIZE_LOG_FILE   默认 /ql/data/log/oci_a1_resize/poll.log。apply 的轮询输出写进这份自管
                       日志：最新一行在最前面，只保留最近 OCI_RESIZE_LOG_LINES 行（默认 2000），
                       因此文件不会无限增长。青龙「日志管理」里可直接打开。
  OCI_RESIZE_ATTEMPTS   每轮最多尝试提交几次，默认 2（1-5）。
  OCI_RESIZE_GAP_SECONDS  两次提交之间隔几秒，默认 5（1-60）。
  OCI_RESIZE_RUN_BUDGET_SECONDS  每轮可开始新提交的时间预算，默认 75 秒（30-110）。
  TG_NOTIFY_CONFIG    复用青龙的 BotToken|ChatID|APIHost；APIHost 留空（保留末尾 |）
                      使用 https://api.telegram.org，也可填可信的 HTTPS 代理地址。

每台实例只在一个青龙面板调度，状态目录须支持文件锁。保持定时任务启用，进程退出后
由下次 cron 重新启动。支持实例模式的青龙请在「编辑任务 → 实例模式」选「多实例」，
让持锁进程跑完，重复启动的进程会自行退出。累计轮数和提交尝试数从启用新版起按实例统计，
每次调用升配 API 前落盘，同一轮的首次提交同时计一轮。
同一轮内仍使用 OCI_RESIZE_ATTEMPTS 和 OCI_RESIZE_GAP_SECONDS。
apply 不查容量报告：CreateComputeCapacityReport 只描述「该 AD 还能新建多少」，对原地升配没有
预测力（报告说有时 500，说没有时宿主仍可能有空位），还多花一次慢调用；check 模式才查。
只有本任务取得这次 PUT 的 OCI 受理回执（200/202），且随后的查询确认实例以 4 OCPU / 24 GB
运行时才通知。
遇到 5xx、超时等结果未知的情况时，OCI 可能已经生成工作请求。任务会回读实例，
查询该次提交的工作请求或该实例的在途请求
（oci.work_requests.WorkRequestClient，需 inspect work-requests 权限）；实例未变且无在途
请求时可重新提交。读不到实例或工作请求时保留标记，下次定时核对。中断后遇到未满 90 秒的
标记会先等待 OCI 状态同步。遇到 429 至少退避 2 分钟，并遵守更长的 Retry-After。
旧版或结果未知的请求只有 .pending 不会补报成功，需到控制台核实。
TG 确认成功后不再重复发送。直发失败会尝试青龙系统通知，后续按退避时间重试 TG；
若 TG 已收件但响应丢失，或进程在回执写入前退出，重试可能重复。收到 TG 成功消息后可禁用任务。
"""

import builtins
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from email.utils import parsedate_to_datetime
import hashlib
import html
import io
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


SHAPE = "VM.Standard.A1.Flex"
CPU, MEMORY = 4, 24
ACK = "ACCEPT_COST_AND_REBOOT"
DEFAULT_STATE = "/ql/data/oci-a1-resize"
DEFAULT_CONFIG = "/ql/data/config/oci/config"
DEFAULT_LOG_FILE = "/ql/data/log/oci_a1_resize/poll.log"
DEFAULT_LOG_LINES = 2000
INSTANCE_OCID = re.compile(r"ocid1\.instance\.[a-z0-9-]+\.[a-z0-9-]+\.[a-z0-9.-]+")
# 已提交或意外退出后，给实例和工作请求列表留出状态同步时间。
STALE_SECONDS = 90


class ConfigError(ValueError):
    pass


class RollingLog:
    """自管日志：最新一行在最前面，只保留最近若干行，文件大小恒定。"""

    def __init__(self, path=DEFAULT_LOG_FILE, lines=DEFAULT_LOG_LINES):
        self.path = Path(path)
        self.lines = lines

    def write(self, text):
        import fcntl

        stamp = datetime.now().strftime("%m-%d %H:%M:%S")
        block = "".join("{} {}\n".format(stamp, line.rstrip("\n"))
                        for line in str(text).splitlines() if line.strip())
        if not block:
            return
        try:
            self.path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
            with self.path.with_name(self.path.name + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    old = self.path.read_text("utf-8", errors="replace")
                except (FileNotFoundError, OSError):
                    old = ""
                kept = (block + old).splitlines(keepends=True)[:self.lines]
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text("".join(kept), "utf-8")
                os.replace(tmp, self.path)
        except OSError as exc:
            # 日志写不进去不能拖垮轮询，退回标准输出（青龙任务日志）。
            sys.__stdout__.write("日志写入失败（{}）。\n".format(type(exc).__name__))

    @contextmanager
    def capture(self):
        """把本进程输出改投到自管日志，青龙那边不再逐轮追加。"""
        target = self

        class Sink(io.TextIOBase):
            def write(self, text):
                target.write(text)
                return len(text)

            def flush(self):
                return None

        sink = Sink()
        with redirect_stdout(sink), redirect_stderr(sink):
            yield


def settings(env):
    instance_id = env.get("OCI_INSTANCE_ID", "").strip()
    if not INSTANCE_OCID.fullmatch(instance_id):
        raise ConfigError("OCI_INSTANCE_ID 要填实例的完整 OCID（ocid1.instance…）。")
    mode = env.get("OCI_RESIZE_MODE", "check").strip().lower()
    if mode not in ("check", "apply"):
        raise ConfigError("OCI_RESIZE_MODE 只能是 check 或 apply。")
    if mode == "apply" and env.get("OCI_RESIZE_ACK") != ACK:
        raise ConfigError("apply 需要 OCI_RESIZE_ACK=ACCEPT_COST_AND_REBOOT，确认费用与重启。")
    state_dir = Path(env.get("OCI_RESIZE_STATE_DIR", DEFAULT_STATE)).expanduser()
    if mode == "apply" and not state_dir.is_absolute():
        raise ConfigError("OCI_RESIZE_STATE_DIR 要用持久目录的绝对路径。")
    return instance_id, mode == "apply", state_dir


def log_settings(env):
    path = Path(env.get("OCI_RESIZE_LOG_FILE", "").strip() or DEFAULT_LOG_FILE).expanduser()
    raw = env.get("OCI_RESIZE_LOG_LINES", "").strip()
    if not raw:
        return path, DEFAULT_LOG_LINES
    try:
        lines = int(raw)
    except ValueError:
        raise ConfigError("OCI_RESIZE_LOG_LINES 必须是整数。")
    if not 50 <= lines <= 20000:
        raise ConfigError("OCI_RESIZE_LOG_LINES 必须在 50 到 20000 之间。")
    return path, lines


def attempt_plan(env):
    """同一轮内的提交次数、间隔与时间预算。"""
    def number(name, default, low, high):
        raw = env.get(name, "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError("{} 必须是整数。".format(name))
        if not low <= value <= high:
            raise ConfigError("{} 必须在 {} 到 {} 之间。".format(name, low, high))
        return value

    return (number("OCI_RESIZE_ATTEMPTS", 2, 1, 5),
            number("OCI_RESIZE_GAP_SECONDS", 5, 1, 60),
            number("OCI_RESIZE_RUN_BUDGET_SECONDS", 75, 30, 110))


def marker_path(state_dir, instance_id):
    tag = hashlib.sha256(instance_id.encode("ascii")).hexdigest()[:24]
    return Path(state_dir) / (tag + ".pending")


@contextmanager
def polling_database(marker):
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(marker.with_suffix(".notify.sqlite3")))) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS polling (id INTEGER PRIMARY KEY, "
                       "rounds INTEGER NOT NULL, attempts INTEGER NOT NULL, retry_at REAL NOT NULL)")
            db.execute("INSERT OR IGNORE INTO polling VALUES (1, 0, 0, 0)")
        yield db


def existing_polling_state(db):
    # Legacy notification databases may have only the delivery table.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'polling'").fetchone():
        return db.execute("SELECT rounds, attempts, retry_at FROM polling WHERE id = 1").fetchone()
    return None


def cooling_down(retry_at):
    remaining = math.ceil(retry_at - time.time())
    if remaining > 0:
        print("OCI 限流退避还剩 {} 秒，等待后续定时启动。".format(remaining))
        return True
    return False


def record_attempt(stats, attempt):
    # Commit at dispatch so a killed worker cannot lose an in-flight attempt.
    with stats:
        stats.execute("UPDATE polling SET rounds = rounds + ?, attempts = attempts + 1 WHERE id = 1",
                      (int(attempt == 1),))
        rounds, total = stats.execute("SELECT rounds, attempts FROM polling WHERE id = 1").fetchone()
        print("累计第 {} 轮，本轮第 {} 次提交（累计第 {} 次），申请 4 OCPU / 24 GB。".format(
            rounds, attempt, total), flush=True)


def rate_limit_delay(headers):
    value = headers.get("retry-after") or headers.get("Retry-After") or ""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            seconds = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            seconds = 0
    return max(120, seconds)


def record_rate_limit(stats, exc):
    delay = rate_limit_delay(getattr(exc, "headers", None) or {})
    with stats:
        stats.execute("UPDATE polling SET retry_at = MAX(retry_at, ?) WHERE id = 1", (time.time() + delay,))
    print("OCI 限流（429），至少等 {} 秒，由青龙定时恢复。".format(delay))


def poll_for_capacity(marker, run_round):
    import fcntl
    import oci

    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the lock file's inode stable. The kernel releases the lock on any process exit.
    with marker.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("同一实例已有轮询任务在运行，本次定时启动退出。")
            return 0

        with polling_database(marker) as stats:
            rounds, total, retry_at = existing_polling_state(stats)
            print("本实例自启用统计以来累计抢占 {} 轮，提交尝试 {} 次。".format(rounds, total), flush=True)
            if cooling_down(retry_at):
                return 0

            time.sleep(random.uniform(0, 5))
            while True:
                try:
                    code = run_round(stats)
                except oci.exceptions.ServiceError as exc:
                    if exc.status != 429:
                        raise
                    record_rate_limit(stats, exc)
                    return 1
                if code is not None:
                    return code
                delay = random.uniform(3, 6)
                print("本轮结束，{:.1f} 秒后开始下一轮。".format(delay), flush=True)
                time.sleep(delay)
                retry_at, = stats.execute("SELECT retry_at FROM polling WHERE id = 1").fetchone()
                if cooling_down(retry_at):
                    return 0


def run_check(marker, run_round):
    import oci

    path = marker.with_suffix(".notify.sqlite3")
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            state = existing_polling_state(db)
        if state and cooling_down(state[2]):
            return 0
    try:
        return run_round()
    except oci.exceptions.ServiceError as exc:
        if exc.status != 429:
            raise
        with polling_database(marker) as stats:
            record_rate_limit(stats, exc)
        return 1


def write_once(path, contents):
    """Create one durable record; never overwrite a concurrent attempt."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as out:
        out.write(contents)
        out.flush()
        os.fsync(out.fileno())
    if hasattr(os, "O_DIRECTORY"):
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return True


def reserve_submission(marker):
    contents = "{} 4 OCPU / 24 GB {} pid={}\n".format(
        datetime.now(timezone.utc).isoformat(), uuid4().hex, os.getpid()).encode("ascii")
    return hashlib.sha256(contents).hexdigest() if write_once(marker, contents) else None


def acceptance_path(marker, event):
    return marker.with_suffix(".{}.accepted".format(event))


def record_acceptance(marker, event, headers):
    work_id = headers.get("opc-work-request-id")
    request_id = work_id or headers.get("opc-request-id") or ""
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9./:_-]{0,512}", request_id):
        request_id = ""
    if work_id and request_id:
        request_id = "work-request=" + request_id
    write_once(acceptance_path(marker, event), (event + "\n" + request_id + "\n").encode("ascii"))


def accepted_event(marker):
    try:
        with marker.open("rb") as source:
            contents = source.read(257)
        if not contents.strip() or len(contents) > 256:
            return None
        event = hashlib.sha256(contents).hexdigest()
        with acceptance_path(marker, event).open("rb") as receipt:
            return event if receipt.readline(66) == (event + "\n").encode("ascii") else None
    except FileNotFoundError:
        return None


def accepted_work_request_id(marker, event):
    with acceptance_path(marker, event).open("rb") as receipt:
        receipt.readline(66)
        value = receipt.readline(540).strip().decode("ascii")
    if value.startswith("work-request="):
        return value[len("work-request="):]
    # Older receipts stored either an OCID or the HTTP request ID on this line.
    return value if value.startswith("ocid1.") else None


def marker_age(marker):
    """Seconds since this submission record was written; None when unreadable."""
    try:
        with marker.open("rb") as source:
            stamp = source.readline(65).split(None, 1)[0].decode("ascii")
        wrote = datetime.fromisoformat(stamp)
    except (OSError, ValueError, IndexError):
        return None
    if wrote.tzinfo is None:
        wrote = wrote.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - wrote).total_seconds())


def marker_writer_alive(marker):
    """True/False when the record names a process we can check; None for older records."""
    try:
        with marker.open("rb") as source:
            text = source.readline(200).decode("ascii", "replace")
    except OSError:
        return None
    match = re.search(r"\bpid=([0-9]{1,10})\b", text)
    if not match:
        return None
    pid = int(match.group(1))
    if pid == os.getpid():
        return False
    try:
        with open("/proc/{}/cmdline".format(pid), "rb") as proc:
            return b"oci_a1_resize" in proc.read(4096)
    except OSError:
        return False


def update_in_flight(reader, read_with_retry, compartment_id, instance_id):
    """True/False when OCI lists running updates for the instance; None if unreadable."""
    try:
        call = reader.list_work_requests
    except AttributeError:
        print("查不了进行中的更新（oci SDK 版本旧）。")
        return None
    try:
        page = {}
        while True:
            answer = read_with_retry(lambda: call(compartment_id, resource_id=instance_id, **page))
            for item in answer.data or []:
                if (getattr(item, "operation_type", "") == "UPDATE_INSTANCE"
                        and getattr(item, "status", "") in ("ACCEPTED", "IN_PROGRESS", "CANCELING")):
                    return True
            token = (getattr(answer, "headers", None) or {}).get("opc-next-page")
            if not token:
                return False
            page["page"] = token
    except Exception as exc:
        if getattr(exc, "status", None) == 429:
            raise
        # Missing work-request permission and a stalled link both mean "cannot confirm".
        print("查不到 OCI 更新任务（{}），改看实例规格。".format(exc_label(exc)))
        return None


def work_request_status(reader, read_with_retry, request_id):
    """failed / succeeded / running for one work request, or None when unreadable."""
    try:
        call = reader.get_work_request
    except AttributeError:
        return None
    try:
        item = read_with_retry(lambda: call(request_id)).data
    except Exception as exc:
        if getattr(exc, "status", None) == 429:
            raise
        print("查不到这次更新任务的状态（{}）。".format(exc_label(exc)))
        return None
    status = str(getattr(item, "status", "")).upper()
    if status in ("FAILED", "CANCELED", "CANCELLED"):
        return "failed"
    if status == "SUCCEEDED":
        return "succeeded"
    return "running"  # ACCEPTED / IN_PROGRESS / CANCELING


def work_request_id(exc):
    """The work request the failed call may still have created, if any."""
    headers = getattr(exc, "headers", None) or {}
    for key in ("opc-work-request-id", "opc_work_request_id"):
        value = headers.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


class NoTelegramRedirect(HTTPRedirectHandler):
    # The bot token is in the URL. Never follow a relay's redirect to a different URL.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_success_telegram(title, body):
    """Return (accepted, retry_after_seconds); never log URLs, response text or secrets."""
    parts = [x.strip() for x in os.getenv("TG_NOTIFY_CONFIG", "").split("|")]
    if len(parts) != 3 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", parts[0]) or not parts[1]:
        print("[通知] 缺少有效的 TG_NOTIFY_CONFIG（BotToken|ChatID|APIHost）。")
        return False, 0
    token, chat_id, host = parts
    host = (host or "https://api.telegram.org").rstrip("/")
    try:
        url = urlsplit(host)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment or "\\" in host
                or any(c.isspace() or ord(c) < 32 for c in host)):
            raise ValueError("invalid APIHost")
        payload = {"chat_id": chat_id, "text": "<b>{}</b>\n{}".format(html.escape(title), html.escape(body)),
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        request = Request("{}/bot{}/sendMessage".format(host, token), method="POST",
                          data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        try:
            reply = build_opener(NoTelegramRedirect()).open(request, timeout=10)
        except HTTPError as exc:
            reply = exc  # Telegram returns retry_after in the JSON body of a 429.
        with reply:
            status = reply.getcode()
            data = json.loads(reply.read(32768))
        if isinstance(data, dict):
            result = data.get("result")
            if (status == 200 and data.get("ok") is True and isinstance(result, dict)
                    and type(result.get("message_id")) is int):
                return True, 0
            params = data.get("parameters")
            if (status == 429 or data.get("error_code") == 429) and isinstance(params, dict):
                delay = params.get("retry_after")
                if type(delay) is int and 0 < delay <= 2**31 - 1:
                    print("[通知] Telegram 限流，稍后自动重试。")
                    return False, delay
        print("[通知] Telegram 未确认发送（HTTP {}）。".format(status))
    except Exception as exc:
        print("[通知] 通知发送失败（{}）。".format(exc_label(exc)))
    return False, 0


def send_panel_fallback(title, body):
    api = getattr(builtins, "QLAPI", None)
    if api is None:
        return False
    try:
        response = api.systemNotify({"title": title, "content": body})
        return response is not False and (not isinstance(response, dict) or response.get("code") == 200)
    except Exception:
        return False


def notify_confirmed(instance, marker, event):
    # The GET must follow this attempt's acceptance; ignore stale or replaced markers.
    if not event or accepted_event(marker) != event:
        return 0
    title = "OCI A1 已确认运行于 4 OCPU / 24 GB"
    name = " ".join((instance.display_name or "A1 实例").split())[:200]
    body = "实例：{}\n可用性域：{}\n规格：4 OCPU / 24 GB\n状态：运行中".format(
        name, instance.availability_domain or "未知")
    # Serialize delivery across cron processes; a crash releases the SQLite lock.
    try:
        with closing(sqlite3.connect(str(marker.with_suffix(".notify.sqlite3")), timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS delivery "
                       "(event TEXT PRIMARY KEY, tg_ok INTEGER, panel_ok INTEGER, next_try REAL)")
            db.execute("INSERT OR IGNORE INTO delivery VALUES (?, 0, 0, 0)", (event,))
            tg_ok, panel_ok, next_try = db.execute(
                "SELECT tg_ok, panel_ok, next_try FROM delivery WHERE event=?", (event,)).fetchone()
            if tg_ok or time.time() < next_try:
                return 0
            counts = existing_polling_state(db)
            if counts:
                body += "\n累计抢占 {} 轮，提交尝试 {} 次".format(counts[0], counts[1])
            ok, delay = send_success_telegram(title, body)
            if not ok and not panel_ok:
                panel_ok = send_panel_fallback(title, body + "\nTelegram 直发未确认，稍后重试。")
            db.execute("UPDATE delivery SET tg_ok=?, panel_ok=?, next_try=? WHERE event=?",
                       (ok, panel_ok, 0 if ok else time.time() + max(600, delay), event))
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorname", "") in ("SQLITE_BUSY", "SQLITE_LOCKED"):
            print("[通知] 其他任务正在发通知，本轮跳过。")
            return 0
        print("[通知] 通知记录读写失败（{}），查状态目录。".format(exc_label(exc)))
        return 1
    print("[通知] Telegram 已确认发送。" if ok else "[通知] Telegram 未确认，保留待补发。")
    return 0 if ok else 1


def positive_number(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def check_capacity(client, models, retry, tenancy_id, instance):
    wanted = models.CreateCapacityReportShapeAvailabilityDetails(
        fault_domain=instance.fault_domain, instance_shape=SHAPE,
        instance_shape_config=models.CapacityReportInstanceShapeConfig(ocpus=CPU, memory_in_gbs=MEMORY),
    )
    query = models.CreateComputeCapacityReportDetails(
        compartment_id=tenancy_id, availability_domain=instance.availability_domain,
        shape_availabilities=[wanted],
    )
    report = retry(lambda: client.create_compute_capacity_report(query)).data
    if report.availability_domain != instance.availability_domain:
        raise ConfigError("容量报告返回了其他可用性域，未提交。")
    rows = report.shape_availabilities or []
    if len(rows) != 1:
        raise ConfigError("容量报告缺少唯一的目标规格，未提交。")
    row = rows[0]
    cfg = row.instance_shape_config
    if (row.instance_shape != SHAPE or row.fault_domain != instance.fault_domain or not cfg
            or (cfg.ocpus, cfg.memory_in_gbs) != (CPU, MEMORY)):
        raise ConfigError("容量报告的机型、容错域或规格不匹配，未提交。")
    if row.availability_status == "OUT_OF_HOST_CAPACITY":
        return False
    if row.availability_status != "AVAILABLE":
        raise ConfigError("容量状态未知，未提交。")
    return row.available_count is None or positive_number(row.available_count)


def exc_label(exc):
    """把常见异常换成看得懂的说法，其余保留名字方便排查。"""
    name = type(exc).__name__
    if name == "RequestException":
        return "网络异常"
    if name == "ServiceError":
        return "OCI 拒绝或出错"
    return name


def service_error_text(exc):
    # ServiceError's full string can include URLs and request details. Do not log it.
    code = str(exc.code or "")
    code = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,90}", code) else "Unknown"
    return "HTTP {} {}".format(exc.status, code)


def on_update_rejection(exc, marker, resolve):
    """Use the work request and instance to distinguish capacity failures from unresolved writes."""
    info = service_error_text(exc)
    message = str(getattr(exc, "message", "")).strip().lower()
    capacity_lost = exc.code == "OutOfHostCapacity" or (
        exc.status == 500 and message.split(".", 1)[0] == "out of host capacity")
    if exc.status in (400, 401, 403, 404, 409, 412, 422):
        marker.unlink()
        if capacity_lost:
            print("被拒（OutOfHostCapacity 宿主没空位）：实例没变，记录已清。")
            return 0
        if exc.status in (409, 412):
            print("被拒（{}）：实例刚被改过，记录已清。".format(info))
            return 0
        print("被拒（{}）：查 OCI 权限和配额，记录已清。".format(info))
        return 1
    # A timeout or 5xx may mean the server already accepted the write; ask OCI before locking.
    state = resolve()
    if state == "not_applied" or (state == "idle" and capacity_lost):
        marker.unlink()
        print("没受理（{}）：OCI 没改，实例没变，记录已清。".format(info))
        return 0
    if state == "applied":
        print("OCI 报错（{}），但实例已是目标规格；记录留着，下轮核对。".format(info))
        return 1
    if state == "in_flight":
        print("OCI 报错（{}），但更新还没结束；记录留着，下轮核对。".format(info))
        return 1
    print("结果不明（{}）：记录留着，去 OCI 控制台确认。".format(info))
    return 1


def run_once(client, reader, tenancy_id, instance_id, *, apply, marker, stats, attempts, gap, budget):
    """Only a retryable round returns None. All other outcomes end this cron invocation."""
    import oci

    no_retry = oci.retry.NoneRetryStrategy()
    models = oci.core.models

    deadline = time.monotonic() + budget

    def read_with_retry(call):
        """Reads are idempotent; retry a stalled link briefly. The PUT never uses this."""
        pause = 2
        for attempt in (1, 2, 3):
            try:
                return call()
            except oci.exceptions.RequestException as exc:
                if attempt == 3 or time.monotonic() >= deadline:
                    raise
                print("读取实例失败（{}），{} 秒后重试。".format(exc_label(exc), pause))
                time.sleep(pause)
                pause = 5

    fresh = {"result": None}  # 失败后回读到的实例，供同一轮的下一次提交复用

    def verify_after_failure(request_id=None):
        """An empty list immediately after a PUT can precede work-request visibility."""
        request_state = work_request_status(reader, read_with_retry, request_id) if request_id else None
        if request_state == "succeeded":
            return "applied"
        try:
            latest_result = read_with_retry(lambda: client.get_instance(instance_id))
        except Exception as exc:
            if getattr(exc, "status", None) == 429:
                raise
            print("读取实例失败（{}），无法确认是否已提交。".format(exc_label(exc)))
            return "unknown"
        fresh["result"] = latest_result
        latest_cfg = latest_result.data.shape_config
        if (latest_cfg and positive_number(latest_cfg.ocpus) and positive_number(latest_cfg.memory_in_gbs)
                and latest_cfg.ocpus >= CPU and latest_cfg.memory_in_gbs >= MEMORY):
            return "applied"
        # 500 也会生成工作请求，多半当场就 FAILED（宿主没空位），据此可确定未受理。
        if request_state == "failed":
            return "not_applied"
        if request_state == "running":
            return "in_flight"
        pending = update_in_flight(reader, read_with_retry, compartment_id, instance_id)
        if pending:
            return "in_flight"
        if pending is False:
            return "idle"
        return "unknown"

    before_get = accepted_event(marker)
    result = read_with_retry(lambda: client.get_instance(instance_id))
    instance = result.data
    compartment_id = getattr(instance, "compartment_id", None) or tenancy_id
    if instance.id != instance_id or instance.shape != SHAPE:
        raise ConfigError("实例 ID 不对或机型不是 VM.Standard.A1.Flex，未提交。")
    if instance.lifecycle_state != "RUNNING":
        print("实例不在运行状态，本轮跳过。")
        return 0
    cfg = instance.shape_config
    if not cfg or not positive_number(cfg.ocpus) or not positive_number(cfg.memory_in_gbs):
        raise ConfigError("当前 CPU 或内存读数不完整，未提交。")
    if (cfg.ocpus, cfg.memory_in_gbs) == (CPU, MEMORY):
        print("实例已是 4 OCPU / 24 GB，本轮跳过。")
        return notify_confirmed(instance, marker, before_get) if before_get else 0
    if cfg.ocpus > CPU or cfg.memory_in_gbs > MEMORY:
        print("CPU 或内存已超过目标，不做降配。")
        return 0
    if not instance.availability_domain or not instance.fault_domain:
        raise ConfigError("读不出实例的可用域/容错域，未提交。")
    place = "可用域 {} / 容错域 {}".format(instance.availability_domain, instance.fault_domain)
    now = "现 {:g} OCPU / {:g} GB".format(cfg.ocpus, cfg.memory_in_gbs)
    # 容量报告只描述「该 AD 还能新建什么」，对原地升配没有预测力（11:14 报告有容量却 500，
    # 现在报告没容量但宿主仍可能有空位），所以 apply 模式不再查询，直接提交；check 模式才查。
    if not apply:
        try:
            available = check_capacity(client, models, read_with_retry, tenancy_id, instance)
            note = "有" if available else "暂无"
        except ConfigError:
            note = "查不到"
        print("{}，{}；容量：{}。".format(place, now, note))
        print("只查容量，没有提交升配。")
        return 0
    print("实例在{}，{}。".format(place, now))
    if marker.exists():
        writer = marker_writer_alive(marker)
        if writer:
            print("{}：上次提交还没结束，本轮跳过。".format(marker.name))
            return 0
        age = marker_age(marker)
        if age is not None and age < STALE_SECONDS:
            print("上次提交距今不足 {} 秒，等待下次定时核对。".format(STALE_SECONDS))
            return 0
        work_id = accepted_work_request_id(marker, before_get) if before_get else None
        status = work_request_status(reader, read_with_retry, work_id) if work_id else None
        if status == "running":
            print("上次受理的工作请求仍在运行，等待下次定时核对。")
            return 0
        if status != "failed":
            pending = update_in_flight(reader, read_with_retry, compartment_id, instance_id)
            if pending is not False:
                print("尚未确认上次更新已结束，保留记录，等待下次定时核对。")
                return 0
        if status == "succeeded":
            latest = read_with_retry(lambda: client.get_instance(instance_id))
            if latest.headers.get("etag") != result.headers.get("etag"):
                print("工作请求成功后实例版本已变化，保留回执，下次定时核对新规格。")
                return 0
        marker.unlink()
        print("上次更新已结束，当前规格仍低于目标，继续尝试。")

    for attempt in range(1, attempts + 1):
        if attempt > 1:
            if time.monotonic() + gap >= deadline:
                break
            time.sleep(gap)
            if result is None:
                result = read_with_retry(lambda: client.get_instance(instance_id))
            instance = result.data
            cfg = instance.shape_config
            if instance.lifecycle_state != "RUNNING" or not cfg:
                print("第 {} 次提交前：实例不在运行状态，跳过。".format(attempt))
                return 0
            if (cfg.ocpus, cfg.memory_in_gbs) == (CPU, MEMORY):
                print("第 {} 次提交前：实例已是目标规格，跳过。".format(attempt))
                receipt = accepted_event(marker)
                return notify_confirmed(instance, marker, receipt) if receipt else 0
            if cfg.ocpus > CPU or cfg.memory_in_gbs > MEMORY:
                print("CPU 或内存已超过目标，不做降配。")
                return 0
        if time.monotonic() >= deadline:
            break
        etag = result.headers.get("etag") or result.headers.get("ETag")
        if not isinstance(etag, str) or etag.strip() in ("", "*"):
            raise ConfigError("实例没返回版本标记 ETag，未提交。")
        target = models.UpdateInstanceDetails(shape_config=models.UpdateInstanceShapeConfigDetails(
            ocpus=CPU, memory_in_gbs=MEMORY))
        fresh["result"] = None
        event = reserve_submission(marker)
        if not event:
            print("另一个任务正在提交，本轮跳过。")
            return 0
        record_attempt(stats, attempt)
        try:
            response = client.update_instance(instance_id, target, if_match=etag, retry_strategy=no_retry)
        except oci.exceptions.ServiceError as exc:
            if exc.status == 429:
                record_rate_limit(stats, exc)
                marker.unlink()
                return 1
            code = on_update_rejection(exc, marker, lambda: verify_after_failure(work_request_id(exc)))
            if code != 0:
                return code
            result = fresh["result"]  # 回读成功就省掉下一次提交前的读取
            continue  # 本次未被受理（多半是 500 缺容量），隔一会儿再试
        except Exception as exc:
            print("提交结果不明（{}），保留记录，下次定时核对。".format(exc_label(exc)))
            return 1
        if response.status not in (200, 202):
            print("OCI 返回无法识别的内容，记录留着，去控制台确认。")
            return 1
        try:
            record_acceptance(marker, event, getattr(response, "headers", None) or {})
        except OSError as exc:
            print("OCI 已受理，但记录没写下来（{}）；下轮不重复提交。".format(exc_label(exc)))
            return 1
        print("OCI 已受理（第 {} 次提交），下轮核对规格。".format(attempt))
        return 0
    else:
        print("本轮 {} 次提交均未受理。".format(attempts))
        return None
    print("本轮提交预算 {} 秒已用完。".format(budget))
    return None


def report_failure(rolling, message):
    if rolling is not None:
        rolling.write(message)
    print(message)


def main():
    rolling = None
    try:
        instance_id, apply, state_dir = settings(os.environ)
        attempts, gap, budget = attempt_plan(os.environ)
        log_path, log_lines = log_settings(os.environ)
    except ConfigError as exc:
        print(exc)
        return 2
    try:
        import oci
    except ImportError:
        print("在青龙依赖管理的 Python3 装 oci SDK 2.x。")
        return 2
    try:
        config = oci.config.from_file(
            file_location=os.environ.get("OCI_CONFIG_FILE", DEFAULT_CONFIG),
            profile_name=os.environ.get("OCI_CONFIG_PROFILE", "DEFAULT"))
        oci.config.validate_config(config)
        # Prevent implicit replays of a PUT on malformed headers or HTTP redirects.
        os.environ["OCI_HEADER_PARSING_ERROR_MAX_RETRIES"] = "0"
        no_retry = oci.retry.NoneRetryStrategy()
        client = oci.core.ComputeClient(config, timeout=(10, 20), retry_strategy=no_retry)
        client.base_client.session.max_redirects = 0
        reader = client
        if apply and getattr(oci, "work_requests", None) is not None:
            try:
                reader = oci.work_requests.WorkRequestClient(config, timeout=(10, 20), retry_strategy=no_retry)
            except Exception:
                reader = client
        marker = marker_path(state_dir, instance_id)

        def run_round(stats=None):
            return run_once(client, reader, config["tenancy"], instance_id, apply=apply, marker=marker,
                            stats=stats, attempts=attempts, gap=gap, budget=budget)

        if not apply:
            return run_check(marker, run_round)
        rolling = RollingLog(log_path, log_lines)
        rolling.write("轮询进程启动（pid {}），每轮间隔 3-6 秒，日志保留最近 {} 行。".format(
            os.getpid(), log_lines))
        with rolling.capture():
            return poll_for_capacity(marker, run_round)
    except ConfigError as exc:
        report_failure(rolling, str(exc))
    except oci.exceptions.ServiceError as exc:
        report_failure(rolling, "OCI 调用失败（{}），本次运行结束。".format(service_error_text(exc)))
        if exc.status == 429:
            report_failure(rolling, "被限流，把青龙任务间隔调大。")
    except Exception as exc:
        report_failure(rolling, "任务失败（{}）：{}".format(exc_label(exc), str(exc)[:300]))
        report_failure(rolling, "请检查 OCI 密钥、网络和状态目录；下次定时会重新启动任务。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
