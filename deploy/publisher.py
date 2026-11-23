"""배포 어댑터. github_pages: 커밋·머지·푸시로 완료. cafe24_sftp: 추가로 변경 파일만 원격 업로드 + HTTP 200 헬스체크."""
from __future__ import annotations

import difflib
import fnmatch
import io
import os
import posixpath
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin


class ProtectedFileError(RuntimeError):
    pass


def _safe_rel(rel: str) -> str:
    p = posixpath.normpath(rel.replace("\\", "/"))
    if p.startswith(("..", "/")) or p in ("", "."):
        raise ValueError(f"허용되지 않는 경로: {rel}")
    return p


class SftpUploader:
    def __init__(self, host: str, user: str, password: str | None = None, port: int = 22, key_file: str | None = None):
        self.host, self.user, self.password, self.port, self.key_file = host, user, password, port, key_file

    def upload(self, remote_root: str, files: dict[str, str]) -> list[str]:
        import paramiko  # 지연 import

        ssh = paramiko.SSHClient()
        ssh.load_system_host_keys()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(self.host, port=self.port, username=self.user, password=self.password, key_filename=self.key_file or None, timeout=20)
        done = []
        try:
            sftp = ssh.open_sftp()
            home = sftp.normalize(".")
            base_root = remote_root if remote_root.startswith("/home/") else posixpath.join(home, remote_root.lstrip("/"))
            for rel, content in files.items():
                remote = posixpath.join(base_root, _safe_rel(rel))
                parts, cur = posixpath.dirname(remote).strip("/").split("/"), ""
                for part in parts:
                    cur += "/" + part
                    try:
                        sftp.stat(cur)
                    except OSError:
                        sftp.mkdir(cur)
                with sftp.open(remote, "wb") as fh:
                    fh.write(content.encode("utf-8"))
                done.append(remote)
        finally:
            ssh.close()
        return done


class FtpUploader:
    def __init__(self, host: str, user: str, password: str, port: int = 21, tls: bool = True):
        self.host, self.user, self.password, self.port, self.tls = host, user, password, port, tls

    def upload(self, remote_root: str, files: dict[str, str]) -> list[str]:
        import ftplib

        ftp = ftplib.FTP_TLS() if self.tls else ftplib.FTP()
        ftp.connect(self.host, self.port, timeout=30)
        ftp.login(self.user, self.password)
        if self.tls:
            ftp.prot_p()
        done = []
        try:
            for rel, content in files.items():
                remote = posixpath.join(remote_root, _safe_rel(rel))
                cur = ""
                for part in posixpath.dirname(remote).strip("/").split("/"):
                    cur += "/" + part
                    try:
                        ftp.mkd(cur)
                    except ftplib.error_perm:
                        pass  # 이미 존재
                ftp.storbinary(f"STOR {remote}", io.BytesIO(content.encode("utf-8")))
                done.append(remote)
        finally:
            ftp.quit()
        return done


def uploader_from_env():
    host, user, pw = os.environ["CAFE24_HOST"], os.environ["CAFE24_USER"], os.getenv("CAFE24_PASSWORD")
    if os.getenv("CAFE24_PROTOCOL", "sftp") == "ftp":
        return FtpUploader(host, user, pw or "", int(os.getenv("CAFE24_PORT", "21")), os.getenv("CAFE24_FTP_TLS", "1") == "1")
    return SftpUploader(host, user, pw, int(os.getenv("CAFE24_PORT", "22")), os.getenv("CAFE24_KEY_FILE"))


@dataclass
class PublishResult:
    mode: str
    commit: str | None = None
    pushed: bool = False
    uploaded: list[str] = field(default_factory=list)
    health: dict[str, int] = field(default_factory=dict)
    ok: bool = True
    rolled_back: bool = False
    artifacts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class Publisher:
    def __init__(self, profile: dict, repo, uploader=None, http=None, sleep=time.sleep,
                 health_retries: int = 3, health_wait_s: float = 5.0):
        self.profile, self.repo, self.uploader, self.http, self.sleep = profile, repo, uploader, http, sleep
        self.health_retries, self.health_wait_s = health_retries, health_wait_s
        self.mode = profile["deploy"]["mode"]
        if self.mode == "cafe24_sftp" and uploader is None:
            raise ValueError("cafe24_sftp 배포에는 uploader가 필요합니다")

    def _guard(self, files) -> None:
        for f in files:
            p = _safe_rel(f)
            base = p.rsplit("/", 1)[-1]
            # '/'가 있는 패턴은 전체 경로, 없는 패턴은 파일명에만 적용(agents.prechecks.match_protected와 동일 규칙)
            if any(fnmatch.fnmatch(p if "/" in pat else base, pat) for pat in self.profile.get("protected_files", [])):
                raise ProtectedFileError(f"보호 파일은 배포할 수 없습니다: {f}")

    def _health(self, files) -> dict[str, int]:
        base = self.profile["deploy"]["base_url"]
        urls = [base] + [urljoin(base, f) for f in files]
        status: dict[str, int] = {}
        for attempt in range(self.health_retries):
            status = {u: self.http.get(u).status for u in urls}
            if all(s == 200 for s in status.values()):
                break
            if attempt < self.health_retries - 1:
                self.sleep(self.health_wait_s)
        return status

    def publish(self, changes: dict[str, str], message: str) -> PublishResult:
        self._guard(changes)  # 검수와 별개의 이중 방어
        res = PublishResult(mode=self.mode)
        previous = {f: self.repo.read(f) for f in changes}
        changed = {f: c for f, c in changes.items() if previous[f] != c}
        if not changed:
            return res
        res.commit = self.repo.commit_and_merge(changed, message)
        self.repo.push()
        res.pushed = True
        if self.mode == "cafe24_sftp":  # 변경 파일만 원격 경로로 업로드
            res.uploaded = self.uploader.upload(self.profile["deploy"]["remote_path"], changed)
            if self.http is not None:
                res.health = self._health(changed)
                res.ok = all(s == 200 for s in res.health.values())
                if not res.ok:  # 헬스체크 실패 시 기존 파일 내용으로 되돌린다(신규 파일은 남겨 두고 보고)
                    restore = {f: c for f, c in previous.items() if f in changed and c is not None}
                    if restore:
                        self.repo.commit_and_merge(restore, f"revert: {message} (헬스체크 실패)")
                        self.repo.push()
                        self.uploader.upload(self.profile["deploy"]["remote_path"], restore)
                        res.rolled_back = True
        return res


class DryRunPublisher:
    """커밋·푸시·업로드 없이 결과물만 로컬에 남긴다: 패치 적용 파일, unified diff, 단어 단위 diff."""

    def __init__(self, profile: dict, repo, out_dir: str | Path):
        self.profile, self.repo, self.out_dir = profile, repo, Path(out_dir)

    def publish(self, changes: dict[str, str], message: str) -> PublishResult:
        for f in changes:  # 실배포와 같은 보호 규칙
            p = _safe_rel(f)
            base = p.rsplit("/", 1)[-1]
            if any(fnmatch.fnmatch(p if "/" in pat else base, pat) for pat in self.profile.get("protected_files", [])):
                raise ProtectedFileError(f"보호 파일은 배포할 수 없습니다: {f}")
        out = self.out_dir / datetime.now(timezone(timedelta(hours=9))).strftime("%Y%m%d_%H%M%S")  # KST
        res = PublishResult(mode="dry_run", ok=True)
        diffs = []
        for rel, new in changes.items():
            old = self.repo.read(rel) or ""
            for side, text in (("before", old), ("after", new)):
                dst = out / side / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(text, encoding="utf-8")
            diffs.append("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel}", f"b/{rel}")))
        (out / "changes.diff").write_text("\n".join(diffs), encoding="utf-8")
        (out / "message.txt").write_text(message + "\n", encoding="utf-8")
        res.artifacts = [str(out / "changes.diff"), str(out / "after")]
        try:  # 압축 HTML은 줄이 길어 단어 단위 diff가 읽기 쉽다
            wd = subprocess.run(["git", "diff", "--no-index", "--word-diff=plain", "--no-color", "before", "after"],
                                cwd=out, capture_output=True, text=True)
            (out / "changes.word.diff").write_text(wd.stdout, encoding="utf-8")
            res.artifacts.append(str(out / "changes.word.diff"))
        except OSError:
            pass
        return res
