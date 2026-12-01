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
  TG_NOTIFY_CONFIG    复用青龙的 BotToken|ChatID|APIHost；APIHost 留空（保留末尾 |）
                      使用 https://api.telegram.org，也可填可信的 HTTPS 代理地址。

每台实例只在一个青龙面板调度；并发任务必须共用支持排他创建的状态目录。
一轮最多提交一次，不在进程内重试。受理或结果未知后保留 .pending 标记，后续只核对
实例。若长期未变更：先禁用任务，去 OCI 核对配置、工作请求和审计；仅在确认更新
未提交、被拒绝或已失败，且没有在途请求后，手动删除日志指明的标记再启用。
只有本任务取得这次 PUT 的 OCI 受理回执，且随后的查询确认实例以 4 OCPU / 24 GB 运行时才通知。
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


class ConfigError(ValueError):
    pass


def settings(env):
    instance_id = env.get("OCI_INSTANCE_ID", "").strip()
    if not INSTANCE_OCID.fullmatch(instance_id):
        raise ConfigError("OCI_INSTANCE_ID 必须是现有实例的完整 OCID。")
    mode = env.get("OCI_RESIZE_MODE", "check").strip().lower()
    if mode not in ("check", "apply"):
        raise ConfigError("OCI_RESIZE_MODE 只能是 check 或 apply。")
    if mode == "apply" and env.get("OCI_RESIZE_ACK") != ACK:
        raise ConfigError("apply 需要 OCI_RESIZE_ACK=ACCEPT_COST_AND_REBOOT，确认费用与重启。")
    state_dir = Path(env.get("OCI_RESIZE_STATE_DIR", DEFAULT_STATE)).expanduser()
    if mode == "apply" and not state_dir.is_absolute():
        raise ConfigError("OCI_RESIZE_STATE_DIR 必须是持久卷内的绝对路径。")
    return instance_id, mode == "apply", state_dir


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
    contents = "{} 4 OCPU / 24 GB {}\n".format(datetime.now(timezone.utc).isoformat(), uuid4().hex).encode("ascii")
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
                    print("[通知] Telegram 限流，将按指定时间重试。")
                    return False, delay
        print("[通知] Telegram 未确认发送（HTTP {}）。".format(status))
    except Exception as exc:
        print("[通知] Telegram 配置、网络或响应异常（{}）。".format(type(exc).__name__))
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
            print("[通知] 其他任务正在处理回执，本轮跳过。")
            return 0
        print("[通知] 无法保存或读取回执，请检查状态卷（{}）。".format(type(exc).__name__))
        return 1
    print("[通知] Telegram 已确认发送。" if ok else "[通知] TG 未确认，保留待投递状态。")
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


def service_error_text(exc):
    # ServiceError's full string can include URLs and request details. Do not log it.
    code = str(exc.code or "")
    code = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,90}", code) else "Unknown"
    return "HTTP {} ({})".format(exc.status, code)


def on_update_rejection(exc, marker):
    info = service_error_text(exc)
    capacity_lost = exc.status in (400, 409) and exc.code == "OutOfHostCapacity"
    # A timeout/unknown 5xx may mean the server already accepted the write.
    if not capacity_lost and exc.status not in (400, 401, 403, 404, 409, 412, 422, 429):
        print("更新结果未知：{}。保留标记 {}；请在 OCI 中核实。".format(info, marker))
        return 1
    marker.unlink()
    if capacity_lost:
        print("提交时容量已用尽，无变更；等待下一轮。")
        return 0
    if exc.status in (409, 412):
        print("实例状态或版本已变化，{}；下一轮重新读取。".format(info))
        return 0
    if exc.status == 429:
        print("OCI 已限流（429）；本轮不重试，请延长青龙任务间隔。")
    else:
        print("OCI 拒绝更新：{}。请检查 IAM、配额和参数。".format(info))
    return 1


def run_once(client, tenancy_id, instance_id, *, apply, state_dir):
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

    def read_with_retry(call):
        """Reads are idempotent; retry a stalled link briefly. The PUT never uses this."""
        pause = 2
        for attempt in (1, 2, 3):
            try:
                return call()
            except oci.exceptions.RequestException as exc:
                if attempt == 3:
                    raise
                print("只读请求失败（{}），{} 秒后重试。".format(type(exc).__name__, pause))
                time.sleep(pause)
                pause = 5

    marker = marker_path(state_dir, instance_id)
    before_get = accepted_event(marker)
    result = read_with_retry(lambda: client.get_instance(instance_id))
    instance = result.data
    if instance.id != instance_id or instance.shape != SHAPE:
        raise ConfigError("实例 ID 不匹配或不是 VM.Standard.A1.Flex，未提交。")
    if instance.lifecycle_state != "RUNNING":
        print("实例不是 RUNNING，保留当前状态，本轮跳过。")
        return 0
    cfg = instance.shape_config
    if not cfg or not positive_number(cfg.ocpus) or not positive_number(cfg.memory_in_gbs):
        raise ConfigError("当前 CPU 或内存读数不完整，未提交。")
    if (cfg.ocpus, cfg.memory_in_gbs) == (CPU, MEMORY):
        print("已核实实例正在以 4 OCPU / 24 GB 运行；无需变更。")
        return notify_confirmed(instance, marker, before_get) if before_get else 0
    if cfg.ocpus > CPU or cfg.memory_in_gbs > MEMORY:
        print("当前配置至少一项已高于目标，不执行降配。")
        return 0
    if apply and marker.exists():
        print("实例未达到目标，但已有提交记录 {}；本轮不重发，请核对 OCI。".format(marker))
        return 0
    if not instance.availability_domain or not instance.fault_domain:
        raise ConfigError("无法确定现有实例的 AD/FD，未提交。")
    available = check_capacity(client, models, read_with_retry, tenancy_id, instance)
    print("{} / {}，当前 {:g} OCPU / {:g} GB；4 OCPU / 24 GB：{}。".format(
        instance.availability_domain, instance.fault_domain, cfg.ocpus, cfg.memory_in_gbs,
        "有容量" if available else "暂无容量"))
    if not available or not apply:
        if available:
            print("check 模式只查容量，未升配。")
        return 0
    etag = result.headers.get("etag") or result.headers.get("ETag")
    if not isinstance(etag, str) or etag.strip() in ("", "*"):
        raise ConfigError("实例缺少有效 ETag，未提交。")
    target = models.UpdateInstanceDetails(shape_config=models.UpdateInstanceShapeConfigDetails(
        ocpus=CPU, memory_in_gbs=MEMORY))
    event = reserve_submission(marker)
    if not event:
        print("另一轮任务已有提交记录，本轮跳过。")
        return 0
    try:
        response = client.update_instance(instance_id, target, if_match=etag, retry_strategy=no_retry)
    except oci.exceptions.ServiceError as exc:
        return on_update_rejection(exc, marker)
    except Exception as exc:
        print("更新结果未知（{}）；保留标记 {}，请核对 OCI。".format(type(exc).__name__, marker))
        return 1
    if response.status not in (200, 202):
        print("收到意外的更新响应；保留标记 {}，请核对 OCI。".format(marker))
        return 1
    try:
        record_acceptance(marker, event, getattr(response, "headers", None) or {})
    except OSError as exc:
        print("OCI 已受理，但本次通知回执未能保存（{}）；保留提交记录，不重发升配。".format(type(exc).__name__))
        return 1
    print("OCI 已受理升配；下一轮将核对实际规格。提交记录：{}".format(marker))
    return 0


def main():
    try:
        instance_id, apply, state_dir = settings(os.environ)
    except ConfigError as exc:
        print(exc)
        return 2
    try:
        import oci
    except ImportError:
        print("请在青龙依赖管理的 Python3 中安装 Oracle 官方 oci SDK 2.x。")
        return 2
    try:
        config = oci.config.from_file(
            file_location=os.environ.get("OCI_CONFIG_FILE", DEFAULT_CONFIG),
            profile_name=os.environ.get("OCI_CONFIG_PROFILE", "DEFAULT"))
        oci.config.validate_config(config)
        client = oci.core.ComputeClient(config, timeout=(10, 20), retry_strategy=oci.retry.NoneRetryStrategy())
        return run_once(client, config["tenancy"], instance_id, apply=apply, state_dir=state_dir)
    except ConfigError as exc:
        print(exc)
    except oci.exceptions.ServiceError as exc:
        print("读取实例或容量失败：{}；未提交更新。".format(service_error_text(exc)))
        if exc.status == 429:
            print("请延长任务间隔。")
    except Exception as exc:
        print("任务失败（{}）：{}".format(type(exc).__name__, str(exc)[:300]))
        print("请检查签名配置、网络及持久目录；未提交更新。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
