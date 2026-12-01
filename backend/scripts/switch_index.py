"""索引版本切换/回滚。

之前回滚要手改 `.env` 里的 `RAG_INDEX_VERSION` 与 `RAG_COLLECTION`，两个值必须
同时改对：只改版本会让服务去读旧版 BM25、却仍查新集合（或反过来），表现为
"检索得到片段但来源对不上"。这里把这件事变成一条命令，并在写盘前做三项校验。

用法：
    python scripts/switch_index.py --list
    python scripts/switch_index.py --to knowledge-v3            # 只检查并打印，不改文件
    python scripts/switch_index.py --to knowledge-v3 --apply    # 备份 .env 后写入

注意：改完必须重启后端。配置是进程启动时读入的，服务实例持有索引与集合名，
热改 .env 不会生效。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BM25_DIR = ROOT / "knowledge" / "index" / "bm25"
ENV_FILE = ROOT / ".env"

KNOWN_DOMAINS = ("nutrition", "cooking")
_VERSION_RE = re.compile(r"^(?P<domain>[a-z]+)\.(?P<version>knowledge-v\d+)\.json$")
_LEGACY_RE = re.compile(r"^knowledge-v\d+$")


def collection_for(version: str) -> str:
    return f"orange_diary_{version.replace('knowledge-', 'knowledge_')}"


def scan_versions() -> tuple[dict[str, dict[str, Path]], dict[str, Path]]:
    """扫描 BM25 文件。

    返回 (分域版本, 旧版单文件)。v4 起是 `<domain>.<version>.json`；
    v1–v3 只有一个 `<version>.json`，当前代码按域取文件，直接切过去会加载失败，
    所以旧布局单独归类，不做"看起来能切"的假兼容。
    """
    versions: dict[str, dict[str, Path]] = {}
    legacy: dict[str, Path] = {}
    if not BM25_DIR.is_dir():
        return versions, legacy
    for path in sorted(BM25_DIR.glob("*.json")):
        match = _VERSION_RE.match(path.name)
        if match:
            versions.setdefault(match.group("version"), {})[match.group("domain")] = path
        elif _LEGACY_RE.match(path.stem):
            legacy[path.stem] = path
    # 同名版本两者都有时以分域为准（v4 就是过渡状态），legacy 只留真正不可切换的。
    legacy = {version: path for version, path in legacy.items() if version not in versions}
    return versions, legacy


def chunk_counts(path: Path) -> int:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return -1
    return len(body.get("chunks") or [])


def qdrant_points(collection: str, base_url: str = "http://127.0.0.1:6333") -> int | None:
    """集合存在返回点数；不存在返回 0；连不上返回 None（不阻断 dry-run）。"""
    try:
        with urllib.request.urlopen(f"{base_url}/collections/{collection}", timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return int((body.get("result") or {}).get("points_count") or 0)
    except urllib.error.HTTPError:
        return 0
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def list_versions() -> int:
    versions, legacy = scan_versions()
    if not versions and not legacy:
        print("没有找到任何 BM25 文件，先跑入索引脚本")
        return 1
    print("| 版本 | 布局 | 集合 | 域与片段数 | Qdrant 点数 |")
    print("|---|---|---|---|---|")
    for version, by_domain in sorted(versions.items()):
        cells = []
        for domain in KNOWN_DOMAINS:
            path = by_domain.get(domain)
            cells.append(f"{domain}:{chunk_counts(path)}" if path else f"{domain}:-")
        points = qdrant_points(collection_for(version))
        points_text = "不可达" if points is None else str(points)
        print(
            f"| {version} | 分域 | {collection_for(version)} | {', '.join(cells)} | {points_text} |"
        )
    for version, path in sorted(legacy.items()):
        if version in versions:
            # 只有旧单文件、没有分域文件的历史版本才需要提示；v4 的分域布局已在上面列出。
            continue
        points = qdrant_points(collection_for(version))
        points_text = "不可达" if points is None else str(points)
        print(
            f"| {version} | 旧版单文件（不可切换） | {collection_for(version)} | "
            f"all:{chunk_counts(path)} | {points_text} |"
        )
    return 0


def read_env_lines() -> list[str]:
    if not ENV_FILE.is_file():
        return []
    return ENV_FILE.read_text(encoding="utf-8").splitlines()


def upsert(lines: list[str], key: str, value: str) -> list[str]:
    """只替换目标行；不存在就追加，其他行原样保留（注释与顺序都不动）。"""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = f"{key}={value}"
            return lines
    lines.append(f"{key}={value}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="切换/回滚 RAG 索引版本")
    parser.add_argument("--list", action="store_true", help="列出可用版本与集合状态")
    parser.add_argument("--to", default=None, help="目标索引版本，如 knowledge-v3")
    parser.add_argument("--apply", action="store_true", help="真的写入 .env（默认只检查）")
    parser.add_argument("--qdrant-url", default="http://127.0.0.1:6333")
    args = parser.parse_args()

    if args.list or not args.to:
        return list_versions()

    versions, legacy = scan_versions()
    # 同名版本可能既有旧单文件又有分域文件（v4 就是这种过渡状态）：以分域为准。
    if args.to not in versions and args.to in legacy:
        print(
            f"{args.to} 是旧版单文件索引（{legacy[args.to].name}），没有分域文件。\n"
            "当前检索按域取 `nutrition.<version>.json`，切过去会直接抛『BM25 索引不存在』；\n"
            "它的向量点也没有 knowledge_domain 字段，带域过滤后会被全部排除。\n"
            "要回滚到这个版本需要改代码（去掉域过滤），不要只改 .env。"
        )
        return 2
    if args.to not in versions:
        options = sorted(versions) + sorted(legacy)
        print(f"目标版本 {args.to} 不存在；可选：{', '.join(options)}")
        return 1

    by_domain = versions[args.to]
    missing = [domain for domain in KNOWN_DOMAINS if domain not in by_domain]
    collection = collection_for(args.to)
    points = qdrant_points(collection, args.qdrant_url)

    print(f"目标版本：{args.to}")
    print(f"目标集合：{collection}")
    for domain in KNOWN_DOMAINS:
        path = by_domain.get(domain)
        print(f"  {domain}: {'缺失' if path is None else f'{path.name}（{chunk_counts(path)} 片段）'}")
    if points is None:
        print("  Qdrant：连不上，集合是否存在未校验（dry-run 可以继续）")
    elif points == 0:
        print("  Qdrant：集合不存在或为空——切过去会全部判 no_evidence")
    else:
        print(f"  Qdrant：{points} 个点")

    if missing:
        # 缺域的版本仍可切换（例如只评营养域），但必须显式知道后果。
        print(f"\n[警告] 缺少 {', '.join(missing)} 域的分域索引：该域会检索不到任何东西")
    if points == 0:
        print("\n[阻止] 目标集合不存在/为空，拒绝写盘：这会直接把检索变成全空")
        return 2

    lines = upsert(upsert(read_env_lines(), "RAG_INDEX_VERSION", args.to), "RAG_COLLECTION", collection)
    if not args.apply:
        print("\n将要写入 .env：")
        print(f"  RAG_INDEX_VERSION={args.to}")
        print(f"  RAG_COLLECTION={collection}")
        print("\n这是 dry-run，没有改文件。确认无误后加 --apply。")
        return 0

    if ENV_FILE.is_file():
        backup = ENV_FILE.with_name(f".env.bak-{date.today().isoformat()}-{int(time.time())}")
        shutil.copy2(ENV_FILE, backup)
        print(f"\n已备份 {ENV_FILE.name} → {backup.name}")
    ENV_FILE.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    print(f"已写入 {ENV_FILE}")
    print("下一步：重启后端进程（配置只在启动时读取，热改 .env 不生效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
