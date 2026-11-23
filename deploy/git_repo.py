"""소스 레포 버전 관리: 작업 브랜치 커밋 → main 머지 → 푸시. git 실행기는 주입 가능(테스트에서 mock)."""
from __future__ import annotations

import base64
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

Runner = Callable[[list[str], str], str]


class GitError(RuntimeError):
    pass


def subprocess_runner(args: list[str], cwd: str) -> str:
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        # 인증 헤더(-c http...extraheader=...)가 예외·로그에 남지 않도록 명령은 가려서 보고한다.
        shown = " ".join("<auth>" if "extraheader" in a else a for a in args)
        raise GitError(f"git 실패({p.returncode}): {shown}\n{p.stderr.strip()[-600:]}")
    return p.stdout.strip()


class GitRepo:
    def __init__(self, path: str | Path, remote: str | None = None, branch: str = "main",
                 runner: Runner = subprocess_runner, token: str | None = None):
        self.path, self.remote, self.branch, self.runner = Path(path), remote, branch, runner
        # 비었거나 자리표시자 값이면 인증 헤더를 붙이지 않는다(공개 레포는 익명 읽기)
        # 실제 GitHub 토큰 형식일 때만 인증 헤더를 붙인다(빈 값·자리표시자면 공개 레포 익명 읽기)
        self._token = token if token and token.startswith(("ghp_", "github_pat_", "gho_", "ghs_", "ghu_")) else None

    def _git(self, *args: str, auth: bool = False) -> str:
        cmd = ["git", "-c", "user.name=geo-bot", "-c", "user.email=geo-bot@users.noreply.github.com"]
        if auth and self._token:  # 토큰을 URL·로그에 남기지 않도록 헤더로만 전달
            b64 = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            cmd += ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64}"]
        return self.runner(cmd + list(args), str(self.path))

    def sync(self, required: bool = True) -> bool:
        """원격 최신화. required=False면 실패해도 로컬 사본으로 계속한다(읽기 전용 작업용)."""
        try:
            self._sync()
            return True
        except GitError as e:
            if required or not (self.path / ".git").exists():
                raise
            print(f"[warn] 원격 동기화 실패, 로컬 사본으로 계속합니다: {str(e).splitlines()[-1][:200]}")
            return False

    def _sync(self) -> None:
        if (self.path / ".git").exists():
            self._git("checkout", self.branch)
            self._git("pull", "--ff-only", "origin", self.branch, auth=True)
        else:
            self.path.mkdir(parents=True, exist_ok=True)
            self._git("clone", "--branch", self.branch, self.remote, ".", auth=True)

    def list_files(self) -> list[str]:
        out = []
        for root, dirs, files in os.walk(self.path):
            dirs[:] = [d for d in dirs if d != ".git"]
            out += [(Path(root) / f).relative_to(self.path).as_posix() for f in files]
        return sorted(out)

    def read(self, rel: str) -> str | None:
        p = self.path / rel
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None

    def commit_and_merge(self, files: dict[str, str], message: str) -> str | None:
        """변경이 있는 파일만 작업 브랜치에 커밋 후 기본 브랜치로 머지. 변경 없으면 None."""
        changed = {f: c for f, c in files.items() if self.read(f) != c}
        if not changed:
            return None
        work = "geo/auto-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        self._git("checkout", "-B", work)
        for rel, content in changed.items():
            p = (self.path / rel).resolve()
            if not p.is_relative_to(self.path.resolve()):
                raise ValueError(f"레포 밖 경로: {rel}")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        self._git("add", "--", *changed)
        self._git("commit", "-m", message)
        self._git("checkout", self.branch)
        self._git("merge", "--no-ff", work, "-m", f"Merge {work}: {message}")
        self._git("branch", "-D", work)
        return self._git("rev-parse", "HEAD")

    def push(self) -> None:
        self._git("push", "origin", self.branch, auth=True)


class SftpMirrorRepo(GitRepo):
    """GitHub 레포 없이 Cafe24 SFTP 원격 폴더를 로컬 git 미러로 동기화하는 어댑터."""

    _EXTS = (".html", ".htm", ".txt", ".xml", ".css", ".js")

    def __init__(self, path: str | Path, remote_root: str, uploader_factory, runner: Runner = subprocess_runner):
        super().__init__(path, remote=None, branch="main", runner=runner)
        self.remote_root = remote_root
        self._uploader_factory = uploader_factory

    def _sync(self) -> None:
        import posixpath
        import paramiko

        if not (self.path / ".git").exists():
            self.path.mkdir(parents=True, exist_ok=True)
            self._git("init", "-b", self.branch)
        u = self._uploader_factory()
        ssh = paramiko.SSHClient()
        ssh.load_system_host_keys()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(u.host, port=u.port, username=u.user, password=u.password, key_filename=u.key_file or None, timeout=20)
        try:
            sftp = ssh.open_sftp()
            home = sftp.normalize(".")
            base = self.remote_root if self.remote_root.startswith("/home/") else posixpath.join(home, self.remote_root.lstrip("/"))

            def _walk(rdir: str, rel_prefix: str = "") -> None:
                for ent in sftp.listdir_attr(rdir):
                    name = ent.filename
                    if name in (".", ".."):
                        continue
                    rpath = posixpath.join(rdir, name)
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    if ent.st_mode and (ent.st_mode & 0o40000):
                        _walk(rpath, rel)
                    elif name.lower().endswith(self._EXTS):
                        dst = self.path / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        with sftp.open(rpath, "rb") as fh:
                            dst.write_bytes(fh.read())

            _walk(base)
        finally:
            ssh.close()
        if self._git("status", "--porcelain"):
            self._git("add", "-A")
            self._git("commit", "-m", "sync from cafe24 sftp")

    def push(self) -> None:
        pass  # 실제 원격 반영은 Publisher의 SftpUploader가 담당

