#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cron: */2 * * * *
new Env('OCI A1 原地升配')

每轮只检查一台现有的 VM.Standard.A1.Flex，仅在原 AD/FD 有货时申请 4 OCPU、24 GB。
不会创建、删除、手动停止实例或更换容错域。容量报告不是预留；受理不等于完成。
青龙最小间隔为 1 分钟；apply 模式每轮开头随机等待 0-5 秒，避免所有轮询挤在同一秒读取同一容量池。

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
  OCI_RESIZE_STATE_DIR  默认 /ql/data/oci-a1-resize；提交记录与通知回执共用可写持久卷。
  OCI_RESIZE_ATTEMPTS   每轮最多提交几次，默认 2（1-5）；只统计真正发出的 PUT。
  OCI_RESIZE_GAP_SECONDS  两次提交之间隔几秒，默认 5（1-60）。
  OCI_RESIZE_RUN_BUDGET_SECONDS  一轮的总时长上限，默认 75（30-110）。OCI 单次只读耗时
                      实测 2-18 秒，链路抖动时靠它保证本轮不拖过青龙的 2 分钟调度周期。
  TG_NOTIFY_CONFIG    复用青龙的 BotToken|ChatID|APIHost；APIHost 留空（保留末尾 |）
                      使用 https://api.telegram.org，也可填可信的 HTTPS 代理地址。

每台实例只在一个青龙面板调度；并发任务必须共用支持排他创建的状态目录。
apply 模式下一轮最多提交 OCI_RESIZE_ATTEMPTS 次（默认 2），每次间隔 OCI_RESIZE_GAP_SECONDS。
apply 不查容量报告：CreateComputeCapacityReport 只描述「该 AD 还能新建多少」，对原地升配没有
预测力（报告说有时 500，说没有时宿主仍可能有空位），还多花一次慢调用；check 模式才查。
只有本任务取得这次 PUT 的 OCI 受理回执（200/202），且随后的查询确认实例以 4 OCPU / 24 GB
运行时才通知。
5xx、超时等「结果未知」不会永久锁住任务：OCI 对失败的 PUT 也会生成工作请求（缺容量时当场
FAILED），所以提交后回读实例、查询该次提交的工作请求或该实例的在途请求
（oci.work_requests.WorkRequestClient，需 inspect work-requests 权限）；实例未变且无在途
请求即判为未受理，删除标记、重新提交。回读失败或请求仍在处理中则保留标记，下一轮再核对：
标记里记着写入者的 pid，写它的进程还在就绝不重发，进程没了即视为未被受理；旧格式标记
（无 pid）才按 90 秒的单轮执行时长兜底。缺少工作请求权限或 SDK 无此接口时同样按标记判断，
宁可多提交一次也不让任务停摆。
旧版或结果未知的请求只有 .pending 不会补报成功，需到控制台核实。
TG 确认成功后不再重复发送。直发失败会尝试青龙系统通知，后续按退避时间重试 TG；
若 TG 已收件但响应丢失，或进程在回执写入前退出，重试可能重复。收到 TG 成功消息后可禁用任务。
"""

import builtins
from contextlib import closing
import hashlib
import html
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
INSTANCE_OCID = re.compile(r"ocid1\.instance\.[a-z0-9-]+\.[a-z0-9-]+\.[a-z0-9.-]+")
# 单轮最长执行时间（0-5 秒错峰 + 只读重试 + 20 秒 PUT 超时，实测 23-36 秒）：
# 标记比这更老，说明写下它的进程已经结束。真正的「在途」判断靠工作请求，不靠时间。
STALE_SECONDS = 90


class ConfigError(ValueError):
    pass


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


def attempt_plan(env):
    """每轮提交次数与间隔；上限保守，避免把一轮拖过青龙调度周期。"""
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
    request_id = headers.get("opc-work-request-id") or headers.get("opc-request-id") or ""
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9./:_-]{0,512}", request_id):
        request_id = ""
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


def update_in_flight(reader, read_with_retry, tenancy_id, instance_id):
    """True/False when OCI lists running updates for the instance; None if unreadable."""
    try:
        call = reader.list_work_requests
    except AttributeError:
        print("查不了进行中的更新（oci SDK 版本旧）。")
        return None
    try:
        answer = read_with_retry(lambda: call(tenancy_id, resource_id=instance_id))
    except Exception as exc:
        # Missing work-request permission and a stalled link both mean "cannot confirm".
        print("查不到 OCI 更新任务（{}），改看实例规格。".format(exc_label(exc)))
        return None
    for item in answer.data or []:
        if (getattr(item, "operation_type", "") == "UPDATE_INSTANCE"
                and getattr(item, "status", "") in ("ACCEPTED", "IN_PROGRESS", "CANCELING")):
            return True
    return False


def work_request_status(reader, read_with_retry, request_id):
    """failed / succeeded / running for one work request, or None when unreadable."""
    try:
        call = reader.get_work_request
    except AttributeError:
        return None
    try:
        item = read_with_retry(lambda: call(request_id)).data
    except Exception as exc:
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
    """Handle a rejected or unresolved PUT; resolve() reports applied/in_flight/not_applied/unknown."""
    info = service_error_text(exc)
    capacity_lost = exc.status in (400, 409) and exc.code == "OutOfHostCapacity"
    if capacity_lost or exc.status in (400, 401, 403, 404, 409, 412, 422, 429):
        marker.unlink()
        if capacity_lost:
            print("被拒（OutOfHostCapacity 宿主没空位）：实例没变，记录已清。")
            return 0
        if exc.status in (409, 412):
            print("被拒（{}）：实例刚被改过，记录已清。".format(info))
            return 0
        if exc.status == 429:
            print("被限流（429），本轮停止，记录已清；把青龙任务间隔调大。")
        else:
            print("被拒（{}）：查 OCI 权限和配额，记录已清。".format(info))
        return 1
    # A timeout or 5xx may mean the server already accepted the write; ask OCI before locking.
    state = resolve()
    if state == "not_applied":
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


def run_once(client, tenancy_id, instance_id, *, apply, state_dir, config=None, attempts=1, gap=5, budget=90):
    import oci

    if apply:
        # 固定秒触发的轮询会同时读同一个容量池；先错峰再开始整轮读写。
        time.sleep(random.uniform(0, 5))

    # BaseClient can replay HTTP requests on malformed response headers independently
    # of NoneRetryStrategy. This is a one-shot process; do not replay a possible PUT.
    os.environ["OCI_HEADER_PARSING_ERROR_MAX_RETRIES"] = "0"
    client.base_client.session.max_redirects = 0  # 307/308 otherwise resend the PUT.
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

    # Compute work requests are served by a separate client; fall back if the SDK or config lacks it.
    reader = client
    if config is not None and getattr(oci, "work_requests", None) is not None:
        try:
            reader = oci.work_requests.WorkRequestClient(config, timeout=(10, 20), retry_strategy=no_retry)
        except Exception:
            reader = client

    marker = marker_path(state_dir, instance_id)

    fresh = {"result": None}  # 失败后回读到的实例，供同一轮的下一次提交复用

    def verify_after_failure(assume_absent_ok, request_id=None):
        """applied / in_flight / not_applied / unknown for an unresolved PUT."""
        request_state = work_request_status(reader, read_with_retry, request_id) if request_id else None
        if request_state == "succeeded":
            return "applied"
        try:
            latest_result = read_with_retry(lambda: client.get_instance(instance_id))
        except Exception as exc:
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
        pending = update_in_flight(reader, read_with_retry, tenancy_id, instance_id)
        if pending:
            return "in_flight"
        if pending is False or assume_absent_ok:
            return "not_applied"
        return "unknown"

    before_get = accepted_event(marker)
    result = read_with_retry(lambda: client.get_instance(instance_id))
    instance = result.data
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
        if writer is None:
            age = marker_age(marker)
            if age is not None and age < STALE_SECONDS:
                print("{}：写下不到 {} 秒，本轮跳过。".format(marker.name, STALE_SECONDS))
                return 0
        if update_in_flight(reader, read_with_retry, tenancy_id, instance_id):
            print("{}：OCI 更新还没结束，本轮跳过。".format(marker.name))
            return 0
        marker.unlink()
        print("{}：上次没成功，实例没变，记录已清。".format(marker.name))

    for attempt in range(1, attempts + 1):
        if time.monotonic() >= deadline:
            print("本轮用满 {} 秒上限，停止提交。".format(budget))
            return 0
        if attempt > 1:
            time.sleep(gap)
            if result is None:
                try:
                    result = read_with_retry(lambda: client.get_instance(instance_id))
                except Exception as exc:
                    print("第 {} 次提交前：读实例失败（{}），跳过。".format(attempt, exc_label(exc)))
                    return 0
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
        print("第 {} 次提交：升到 4 OCPU / 24 GB。".format(attempt))
        try:
            response = client.update_instance(instance_id, target, if_match=etag, retry_strategy=no_retry)
        except oci.exceptions.ServiceError as exc:
            # A 5xx usually still creates a work request; ask OCI whether it failed or is running.
            request_id = work_request_id(exc)

            def resolve(request_id=request_id):
                return verify_after_failure(assume_absent_ok=True, request_id=request_id)

            code = on_update_rejection(exc, marker, resolve)
            if code != 0 or exc.status == 429:
                return code
            result = fresh["result"]  # 回读成功就省掉下一次提交前的读取
            continue  # 本次未被受理（多半是 500 缺容量），隔一会儿再试
        except Exception as exc:
            if verify_after_failure(assume_absent_ok=False) == "not_applied":
                marker.unlink()
                print("没送到（{}）：请求没发出去，实例没变，记录已清。".format(exc_label(exc)))
                result = fresh["result"]
                continue
            print("结果不明（{}）：记录留着，去 OCI 控制台确认。".format(exc_label(exc)))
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
    print("本轮 {} 次提交都没成功，等下轮。".format(attempts))
    return 0


def main():
    try:
        instance_id, apply, state_dir = settings(os.environ)
        attempts, gap, budget = attempt_plan(os.environ)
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
        client = oci.core.ComputeClient(config, timeout=(10, 20), retry_strategy=oci.retry.NoneRetryStrategy())
        return run_once(client, config["tenancy"], instance_id, apply=apply, state_dir=state_dir,
                        config=config, attempts=attempts, gap=gap, budget=budget)
    except ConfigError as exc:
        print(exc)
    except oci.exceptions.ServiceError as exc:
        print("读取实例或容量失败：{}，未提交。".format(service_error_text(exc)))
        if exc.status == 429:
            print("被限流，把青龙任务间隔调大。")
    except Exception as exc:
        print("任务失败（{}）：{}".format(exc_label(exc), str(exc)[:300]))
        print("查 OCI 密钥、网络和状态目录；未提交。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
