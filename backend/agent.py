#!/usr/bin/env python3
"""GPU 服务器采集 agent（雏形，无第三方依赖）

在每台 GPU 服务器上运行：
  python agent.py --server gpu-01 --backend http://<管理机IP>:8000 --interval 15

采集字段：GPU index / UUID / 温度 / 功耗 / 利用率 / 显存。
硬件错误（XID/ECC/NVLink）建议后续直接由 dcgm-exporter 提供，不要用 nvidia-smi 硬解析。
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import socket
import stat
import subprocess
import time
import urllib.request

QUERY = "index,uuid,temperature.gpu,power.draw,utilization.gpu,memory.used,memory.total"
FIELDS = ["index", "uuid", "temperature_c", "power_w", "utilization_pct", "memory_used_mb", "memory_total_mb"]

USERNAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
LOG_TAIL_LINES = 200
LOG_TAIL_BYTES = 128 * 1024

# 命令通道安全参数（main() 中按命令行/环境变量覆盖）：
# - COMMAND_UID：命令 JSON 必须由该 UID（后端容器内 portal 用户）创建，拒绝其他用户投放的文件；
# - MIN_JOB_UID：作业属主 UID 下限，拒绝 root / 系统账号。
COMMAND_UID = int(os.environ.get("PORTAL_COMMAND_UID", "10001"))
MIN_JOB_UID = int(os.environ.get("PORTAL_MIN_JOB_UID", "1000"))


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _read_log_tail(owner: str, path: str) -> list[str]:
    """以作业属主身份读取作业 StdOut 末尾若干行。

    StdOut 路径由提交者控制（如 --output=/etc/shadow），绝不能以 agent 自身（root）
    权限读取后回传给属主。root 运行时用 runuser 降权到属主读取，由内核做权限判断；
    非 root 运行时只读取属主自己拥有的普通文件，且不跟随符号链接。
    """
    if not path or not os.path.isabs(path) or not USERNAME_RE.fullmatch(owner or ""):
        return []
    try:
        user = pwd.getpwnam(owner)
        if not stat.S_ISREG(os.stat(path).st_mode):
            return []
    except (KeyError, OSError):
        return []
    data = b""
    if _is_root():
        try:
            result = subprocess.run(
                ["runuser", "-u", owner, "--", "tail", "-c", str(LOG_TAIL_BYTES), "--", path],
                check=False, timeout=3, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        data = result.stdout[-LOG_TAIL_BYTES:]
    else:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            return []
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != user.pw_uid:
                return []
            os.lseek(fd, max(0, st.st_size - LOG_TAIL_BYTES), os.SEEK_SET)
            data = os.read(fd, LOG_TAIL_BYTES)
        except OSError:
            return []
        finally:
            os.close(fd)
    return data.decode("utf-8", "replace").splitlines()[-LOG_TAIL_LINES:]


def read_nvidia_smi() -> list[dict]:
    out = subprocess.check_output(
        ["nvidia-smi", f"--query-gpu={QUERY}", "--format=csv,noheader,nounits"],
        text=True, encoding="utf-8", errors="replace",
    )
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < len(FIELDS):
            continue
        row = dict(zip(FIELDS, parts))
        for key in ("temperature_c", "power_w", "utilization_pct", "memory_used_mb", "memory_total_mb"):
            try:
                row[key] = float(row[key])
            except ValueError:
                row[key] = None
        row["index"] = int(row["index"])
        row["xid"] = None
        row["state"] = "allocated" if (row.get("utilization_pct") or 0) > 0 else "idle"
        gpus.append(row)
    return gpus


def _slurm_duration(value: str) -> int:
    if not value or value in ("Unknown", "INVALID"):
        return 0
    days = 0
    if "-" in value:
        d, value = value.split("-", 1)
        days = int(d)
    parts = [int(x) for x in value.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _slurm_epoch(value: str) -> int:
    if not value or value in ("Unknown", "N/A"):
        return 0
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except Exception:
        return 0


def _slurm_gpus(line: str) -> int:
    for pattern in (r"TresPerNode=gres:gpu:(\d+)", r"AllocTRES=.*?gres/gpu=(\d+)", r"Tres=.*?gres/gpu=(\d+)"):
        match = re.search(pattern, line)
        if match:
            return int(match.group(1))
    return 0


def read_slurm_jobs() -> list[dict]:
    """读取本机 Slurm 近期作业；scontrol 不可用时返回空列表。"""
    try:
        out = subprocess.check_output(
            ["scontrol", "show", "job", "-o"], text=True,
            encoding="utf-8", errors="replace", timeout=5,
        )
    except Exception:
        return []
    state_map = {
        "PENDING": "pending", "RUNNING": "running", "COMPLETING": "running",
        "CONFIGURING": "running", "SUSPENDED": "running",
        "COMPLETED": "completed", "CANCELLED": "cancelled",
        "FAILED": "failed", "TIMEOUT": "failed", "OUT_OF_MEMORY": "failed",
        "NODE_FAIL": "failed", "PREEMPTED": "cancelled",
    }
    jobs = []
    for line in out.splitlines():
        fields = dict(re.findall(r"(\w+(?:/\w+)?)=(\"[^\"]*\"|\S+)", line))
        job_id = fields.get("JobId", "")
        if not job_id or "." in job_id or "+" in job_id:
            continue
        state_raw = fields.get("JobState", "").split()[0]
        owner_raw = fields.get("UserId", "")
        owner = owner_raw.split("(")[0] if owner_raw else "unknown"
        elapsed = _slurm_duration(fields.get("RunTime", ""))
        time_limit = _slurm_duration(fields.get("TimeLimit", ""))
        try:
            priority = int(fields.get("Priority", "0") or 0)
        except ValueError:
            priority = 0
        mapped_state = state_map.get(state_raw, "pending")
        if mapped_state in ("completed", "failed", "cancelled"):
            progress = 100
        elif state_raw == "RUNNING" and time_limit > 0:
            progress = min(99, max(0, int(round(elapsed * 100 / time_limit))))
        else:
            progress = 0
        try:
            job_id_value = int(job_id)
        except ValueError:
            job_id_value = job_id
        log_tail = _read_log_tail(owner, fields.get("StdOut", "").strip('"'))
        jobs.append({
            "id": job_id_value,
            "name": fields.get("JobName", "slurm-job").strip('"'),
            "owner": owner,
            "state": mapped_state,
            "progress": progress,
            "priority": priority,
            "partition": fields.get("Partition", "gpu"),
            "gpus": _slurm_gpus(line),
            "nodes": int(fields.get("NumNodes", "1") or 1),
            "cpus": int(fields.get("NumCPUs", "1") or 1),
            "qos": fields.get("QOS", "(null)"),
            "account": fields.get("Account", "(null)"),
            "image": "",
            "elapsed": elapsed,
            "submitted": _slurm_epoch(fields.get("SubmitTime", "")),
            "started": _slurm_epoch(fields.get("StartTime", "")),
            "exitCode": 0 if fields.get("ExitCode", "").startswith("0:") else 1,
            "reason": fields.get("Reason", ""),
            "log_tail": log_tail,
        })
    return jobs


# 批处理脚本目录：root 所有、0755，普通用户不可写，避免 /tmp 下的符号链接攻击。
SBATCH_DIR = "/var/lib/starrail-jobs"


def _slurm_time_limit(value: str) -> str:
    """Convert UI time selection to Slurm --time syntax."""
    minutes = {"1h": 60, "4h": 240, "12h": 720, "24h": 1440, "72h": 4320}.get(value, 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


class UntrustedCommand(Exception):
    """命令文件来源不可信（非后端 UID 创建、符号链接、目录可被他人写入等）。"""


def _check_command_dir(command_dir: str) -> None:
    """命令目录不得是符号链接，也不得允许 group/other 写入。"""
    st = os.lstat(command_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise UntrustedCommand(f"{command_dir} 不是普通目录")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise UntrustedCommand(f"{command_dir} 允许 group/other 写入，拒绝处理（应为 0700 或 0755）")
    if COMMAND_UID >= 0 and st.st_uid not in (0, COMMAND_UID):
        raise UntrustedCommand(f"{command_dir} 属主 UID {st.st_uid} 不是 root 或 {COMMAND_UID}")


def _load_command(path: str) -> dict:
    """不跟随符号链接地读取命令 JSON，并校验文件由后端 UID 创建。"""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UntrustedCommand(f"{path} 不是普通文件")
        if COMMAND_UID >= 0 and st.st_uid != COMMAND_UID:
            raise UntrustedCommand(f"{path} 属主 UID {st.st_uid} != 后端 UID {COMMAND_UID}")
        if st.st_size > 256 * 1024:
            raise UntrustedCommand(f"{path} 过大")
        raw = os.read(fd, 256 * 1024)
    finally:
        os.close(fd)
    cmd = json.loads(raw.decode("utf-8"))
    if not isinstance(cmd, dict):
        raise ValueError("command must be a JSON object")
    return cmd


def _write_file_nofollow(path: str, data: bytes, mode: int = 0o644, chown_uid: int = -1) -> None:
    """原子写文件：O_EXCL|O_NOFOLLOW 创建临时文件后 rename，绝不跟随已存在的符号链接。"""
    directory = os.path.dirname(path)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.{os.getpid()}.{time.time_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        os.write(fd, data)
        if chown_uid >= 0 and _is_root():
            os.fchown(fd, chown_uid, -1)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _write_submit_result(result_dir: str, request_id: str, result: dict) -> None:
    if not REQUEST_ID_RE.fullmatch(request_id or ""):
        return
    try:
        payload = json.dumps({"request_id": request_id, **result}, ensure_ascii=False).encode("utf-8")
        _write_file_nofollow(os.path.join(result_dir, f"result-{request_id}.json"), payload,
                             mode=0o644, chown_uid=COMMAND_UID)
    except Exception as exc:
        print(f"write submit result failed {request_id}: {exc}", flush=True)


def _job_user(owner: str):
    """作业属主必须是存在的普通用户：拒绝 root / 系统账号（UID < MIN_JOB_UID）。"""
    if not owner or not USERNAME_RE.fullmatch(owner):
        raise ValueError("invalid owner")
    user = pwd.getpwnam(owner)
    if user.pw_uid < MIN_JOB_UID:
        raise ValueError(f"owner {owner} uid {user.pw_uid} < {MIN_JOB_UID}，拒绝以特权/系统账号提交")
    return user


def _process_sbatch(cmd: dict, request_id: str, result_dir: str) -> None:
    owner = str(cmd.get("owner") or "").strip()
    name = str(cmd.get("name") or "portal-job").strip()
    partition = str(cmd.get("partition") or "gpu").strip()
    account = str(cmd.get("account") or "platform").strip()
    gpus = int(cmd.get("gpus") or 1)
    image = str(cmd.get("image") or "").strip()
    command_line = str(cmd.get("command_line") or "sleep 30").strip()
    time_limit = str(cmd.get("time") or "1h")

    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        raise ValueError("invalid job name")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", partition):
        raise ValueError("invalid partition")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", account):
        raise ValueError("invalid account")
    if gpus < 1 or gpus > 8:
        raise ValueError("invalid gpu count")
    if not command_line or len(command_line) > 4096:
        raise ValueError("invalid command")
    user = _job_user(owner)
    home = user.pw_dir or f"/home/{owner}"
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", home) or ".." in home:
        raise ValueError("invalid home directory")

    os.makedirs(SBATCH_DIR, mode=0o755, exist_ok=True)
    st = os.lstat(SBATCH_DIR)
    if (stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise UntrustedCommand(f"{SBATCH_DIR} 必须是 agent 用户所有、group/other 不可写的目录")
    script_path = os.path.join(SBATCH_DIR, f"{request_id}.sb")
    # 输出写到属主家目录（slurmd 以属主身份创建），不再放在全局可写的 /tmp。
    output_path = f"{home}/starrail-%x-%j.out"
    script = f"""#!/bin/bash
#SBATCH --job-name={name}
#SBATCH --partition={partition}
#SBATCH --account={account}
#SBATCH --gres=gpu:{gpus}
#SBATCH --time={_slurm_time_limit(time_limit)}
#SBATCH --output={output_path}
#SBATCH --error={output_path}
#SBATCH --chdir={home}
# 先执行一条非注释命令，结束 SBATCH 指令头，防止用户命令中的
# "#SBATCH ..." 被 Slurm 当作资源指令覆盖平台校验后的分区/GPU/时长。
true
{command_line}
"""
    # 脚本由 agent（root）持有、0644：属主可读以便 sbatch 提交，但无法在提交前篡改。
    fd = os.open(script_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        os.write(fd, script.encode("utf-8"))
        os.fchmod(fd, 0o644)
    finally:
        os.close(fd)
    try:
        result = subprocess.run(
            ["runuser", "-u", owner, "--", "sbatch", "--parsable", script_path],
            check=False, timeout=8, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    finally:
        # sbatch 提交时 Slurm 已把脚本复制进 spool，本地副本可删除。
        try:
            os.unlink(script_path)
        except OSError:
            pass
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "sbatch failed").strip()[:1000])
    slurm_job_id = (result.stdout or "").strip().split(";")[0]
    _write_submit_result(result_dir, request_id, {
        "ok": True, "owner": owner, "name": name,
        "slurm_job_id": slurm_job_id, "image": image, "gpus": gpus,
    })
    print(f"sbatch {name} owner={owner} job={slurm_job_id} ok", flush=True)


def _discard(path: str) -> None:
    try:
        os.unlink(path)  # unlink 不跟随符号链接，只删除链接本身
    except OSError:
        pass


def process_commands(command_dir: str) -> None:
    """后端通过共享目录下发的 Slurm 命令：scancel 和 sbatch。

    agent 以 root 运行并会以任意普通用户身份提交作业，因此命令文件必须证明来自后端：
    目录不可被他人写入、文件为后端 UID 创建的普通文件；否则拒绝并删除。
    """
    import glob
    if not os.path.isdir(command_dir):
        return
    try:
        _check_command_dir(command_dir)
    except (UntrustedCommand, OSError) as exc:
        print(f"command dir rejected: {exc}", flush=True)
        return
    for path in sorted(glob.glob(os.path.join(command_dir, "sbatch-*.json"))):
        request_id = os.path.basename(path)[len("sbatch-"):-len(".json")]
        if not REQUEST_ID_RE.fullmatch(request_id):
            print(f"sbatch command rejected {path}: invalid request id", flush=True)
            _discard(path)
            continue
        try:
            cmd = _load_command(path)
        except UntrustedCommand as exc:
            print(f"sbatch command rejected {path}: {exc}", flush=True)
            _discard(path)
            continue
        except Exception as exc:
            print(f"sbatch command unreadable {path}: {exc}", flush=True)
            _write_submit_result(command_dir, request_id, {"ok": False, "error": "命令文件无效"})
            _discard(path)
            continue
        try:
            if str(cmd.get("request_id") or request_id) != request_id:
                raise ValueError("request_id mismatch")
            _process_sbatch(cmd, request_id, command_dir)
        except Exception as exc:
            print(f"sbatch command failed {path}: {exc}", flush=True)
            _write_submit_result(command_dir, request_id, {
                "ok": False, "owner": str(cmd.get("owner") or ""), "name": str(cmd.get("name") or ""),
                "error": str(exc)[:1000],
            })
        _discard(path)
    for path in sorted(glob.glob(os.path.join(command_dir, "scancel-*.json"))):
        try:
            cmd = _load_command(path)
            job_id = str(cmd.get("job_id", "")).strip()
            if not job_id or not job_id.isdigit():
                raise ValueError("invalid job_id")
            subprocess.run(["scancel", job_id], check=True, timeout=10,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            print(f"scancel {job_id} ok", flush=True)
        except Exception as exc:
            print(f"scancel command failed {path}: {exc}", flush=True)
        _discard(path)


def mock_gpus(server: str, count: int = 8) -> list[dict]:
    gpus = []
    for i in range(count):
        failed = server.endswith("02") and i < 2
        gpus.append({
            "index": i, "uuid": f"GPU-{server}-{i:02d}", "temperature_c": 78 + i if failed else 44 + i * 2,
            "power_w": 60 + i * 4 if failed else 210 + i * 12,
            "utilization_pct": 0 if failed else 60 + (i * 5) % 35,
            "memory_used_mb": 0 if failed else 18000 + i * 700, "memory_total_mb": 81920,
            "xid": 79 if failed else None, "state": "error" if failed else "allocated",
        })
    return gpus


def post(backend: str, server: str, gpus: list[dict], jobs: list[dict], token: str = "") -> None:
    body = json.dumps({"server": server, "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "gpus": gpus, "jobs": jobs}).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Collector-Token"] = token
    req = urllib.request.Request(
        backend.rstrip("/") + "/api/v1/collector/ingest", data=body,
        headers=headers, method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        print(server, "->", resp.status, resp.read().decode())


def main():
    global COMMAND_UID, MIN_JOB_UID
    parser = argparse.ArgumentParser(description="GPU 服务器采集 agent")
    parser.add_argument("--server", default=socket.gethostname(), help="config.json 中的服务器名，如 gpu-01")
    parser.add_argument("--backend", default="http://127.0.0.1:8000")
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--token", default=os.environ.get("PORTAL_COLLECTOR_TOKEN", ""), help="采集 token（与平台 .env 一致）")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--mock", action="store_true", help="没有 GPU 时发送模拟数据")
    parser.add_argument("--command-dir", default="/home/test/portal-commands")
    parser.add_argument("--command-uid", type=int, default=COMMAND_UID,
                        help="命令文件必须由该 UID 创建（后端容器内 portal 用户，默认 10001；-1 关闭校验，不建议）")
    parser.add_argument("--min-job-uid", type=int, default=MIN_JOB_UID,
                        help="允许提交作业的最小 UID，拒绝 root/系统账号（默认 1000）")
    args = parser.parse_args()
    COMMAND_UID = args.command_uid
    MIN_JOB_UID = args.min_job_uid

    while True:
        try:
            gpus = mock_gpus(args.server) if args.mock else read_nvidia_smi()
            jobs = [] if args.mock else read_slurm_jobs()
            post(args.backend, args.server, gpus, jobs, args.token)
            process_commands(args.command_dir)
        except Exception as exc:
            print("collect failed:", exc)
        if args.once:
            break
        time.sleep(max(1, args.interval))


if __name__ == "__main__":
    main()

