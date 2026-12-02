"""One-command zero-Git GitHub open-source publisher for OmniMail (Python stdlib only).

Uses the official GitHub REST & Git Data API to create a public repository and upload
ONLY the whitelisted open-source files in one clean commit — strictly excluding local
data/, .env, dist/, and __pycache__/.
"""
import base64
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent

ALLOWED_TOP_ITEMS = [
    "server.py",
    "backend",
    "static",
    "start.bat",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.prod.yml",
    "Caddyfile",
    "deploy.sh",
    "pack-for-upload.ps1",
    "publish_to_github.py",
    ".env.example",
    ".gitignore",
    "LICENSE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "DEPLOY.md",
    "README.md",
]

FORBIDDEN_PARTS = {"data", "dist", "__pycache__", ".git", ".env"}
FORBIDDEN_SUFFIXES = (".db", ".db-wal", ".db-shm", ".pyc", ".secret_key", ".zip")


def collect_clean_files() -> List[Tuple[str, bytes]]:
    files: List[Tuple[str, bytes]] = []
    for name in ALLOWED_TOP_ITEMS:
        target = ROOT / name
        if not target.exists():
            continue
        if target.is_file():
            files.append((name.replace("\\", "/"), target.read_bytes()))
        elif target.is_dir():
            for p in sorted(target.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(ROOT)
                if any(part in FORBIDDEN_PARTS for part in rel.parts):
                    continue
                if p.name.endswith(FORBIDDEN_SUFFIXES) or p.name == ".secret_key":
                    continue
                files.append((rel.as_posix(), p.read_bytes()))
    return files


def gh_request(method: str, path: str, token: str, payload: Dict = None) -> Dict:
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OmniMail-Publisher/1.0",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {path} 失败 ({err.code}): {detail}")


def main() -> None:
    print("=" * 64)
    print("  OmniMail · 一键开源发布到 GitHub（免装 Git · 自动排除隐私数据）")
    print("=" * 64)

    files = collect_clean_files()
    print(f"已扫描到 {len(files)} 个纯净开源文件（已自动隔离排除 data/、.env、密钥与本地数据库）。")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("\n请先在 GitHub 生成一个 Fine-grained 或 Classic Personal Access Token（需 repo 权限）：")
        print("  https://github.com/settings/tokens/new?scopes=repo&description=OmniMail-Publish")
        token = getpass.getpass("请输入 GitHub Token（输入时隐藏，不会写入硬盘）: ").strip()
    if not token:
        print("未输入 Token，已取消。")
        sys.exit(1)

    me = gh_request("GET", "/user", token)
    owner = me["login"]
    print(f"\n已验证 GitHub 身份：@{owner}")

    repo_name = input("请输入要创建的仓库名 [默认: omnimail]: ").strip() or "omnimail"
    vis = input("是否公开开源？(y=公开 public / n=私有 private) [默认: y]: ").strip().lower()
    is_private = vis == "n"

    print(f"\n>>> 正在创建仓库 {owner}/{repo_name} ({'private' if is_private else 'public'})...")
    try:
        repo = gh_request(
            "POST",
            "/user/repos",
            token,
            {
                "name": repo_name,
                "description": "OmniMail (全邮汇) — 零依赖多用户开源聚合邮箱工作台（支持 QQ/163/Gmail/Outlook/iCloud 等 12 家主流邮箱，内置 7 层安全防护与自动 HTTPS 部署）",
                "private": is_private,
                "auto_init": True,
            },
        )
        default_branch = repo.get("default_branch", "main")
        print(f"    仓库已创建：{repo['html_url']}")
    except RuntimeError as exc:
        if "422" in str(exc) and "already exists" in str(exc):
            repo = gh_request("GET", f"/repos/{owner}/{repo_name}", token)
            default_branch = repo.get("default_branch", "main")
            print(f"    检测到同名仓库已存在，将推送新提交至分支 {default_branch}：{repo['html_url']}")
        else:
            raise

    ref = gh_request("GET", f"/repos/{owner}/{repo_name}/git/ref/heads/{default_branch}", token)
    parent_sha = ref["object"]["sha"]

    print(f">>> 正在上传 {len(files)} 个开源文件（单提交原子推送）...")
    tree_items = []
    for idx, (rel_path, raw_bytes) in enumerate(files, 1):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        blob = gh_request(
            "POST",
            f"/repos/{owner}/{repo_name}/git/blobs",
            token,
            {"content": b64, "encoding": "base64"},
        )
        mode = "100755" if rel_path.endswith(".sh") else "100644"
        tree_items.append({"path": rel_path, "mode": mode, "type": "blob", "sha": blob["sha"]})
        if idx % 10 == 0 or idx == len(files):
            print(f"    进度：{idx}/{len(files)}")

    # Create fresh root tree (replaces initial stub README cleanly with our full project)
    tree = gh_request("POST", f"/repos/{owner}/{repo_name}/git/trees", token, {"tree": tree_items})
    commit = gh_request(
        "POST",
        f"/repos/{owner}/{repo_name}/git/commits",
        token,
        {
            "message": "feat: initial open-source release of OmniMail (multi-user webmail aggregator)",
            "tree": tree["sha"],
            "parents": [parent_sha],
        },
    )
    gh_request(
        "PATCH",
        f"/repos/{owner}/{repo_name}/git/refs/heads/{default_branch}",
        token,
        {"sha": commit["sha"], "force": False},
    )

    print("\n" + "=" * 64)
    print("  开源发布成功！")
    print(f"  GitHub 仓库地址: https://github.com/{owner}/{repo_name}")
    print("=" * 64)


if __name__ == "__main__":
    main()
