#!/usr/bin/env python3
"""Simulate returned-tape box swaps by replacing TAR files on the host.

The console scans ``*.tar`` files in ``VOLUMES_DIR`` and treats each file
name as a box number.  Replacing a TAR file (the documented simulation of
"换盒") is visible to the container immediately because docker-compose bind
-mounts ``./volumes`` (read-only inside the container, writable on the host).

Examples
--------
# Replace the tape-a box with the bytes of tape-c (run from the repo root):
python3 scripts/simulate_box_swap.py replace volumes tape-a.tar --with volumes/tape-c.tar

# Exchange the contents of two boxes (a -> b and b -> a):
python3 scripts/simulate_box_swap.py exchange volumes tape-a.tar tape-b.tar

# Restore one box from a canonical TAR built by the sample builder:
python3 scripts/build_sample_volumes.py --scenario canonical /tmp/canon
python3 scripts/simulate_box_swap.py replace volumes tape-b.tar --with /tmp/canon/tape-a.tar
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path


def _box_path(volumes_dir: Path, box_id: str) -> Path:
    if "/" in box_id or "\\" in box_id or box_id in (".", ".."):
        raise SystemExit(f"盒号必须是文件名，不能包含路径：{box_id!r}")
    if not box_id.endswith(".tar"):
        raise SystemExit(f"盒号必须以 .tar 结尾：{box_id!r}")
    path = (volumes_dir / box_id).resolve()
    root = volumes_dir.resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise SystemExit(f"盒路径越界：{path}") from exc
    return path


def cmd_replace(args: argparse.Namespace) -> None:
    volumes_dir = Path(args.volumes_dir)
    target = _box_path(volumes_dir, args.box)
    source = Path(args.with_tar).resolve()
    if not source.is_file():
        raise SystemExit(f"来源 TAR 不存在：{source}")
    if not target.parent.is_dir():
        raise SystemExit(f"卷目录不存在：{volumes_dir}")
    shutil.copyfile(source, target)
    print(f"replaced box {target.name} with {source.name} ({source.stat().st_size} bytes)")
    print("-> 在恢复页盘点表对该盒点“重扫”；若直接执行相关恢复，服务端会提示重查该盒。")


def cmd_exchange(args: argparse.Namespace) -> None:
    volumes_dir = Path(args.volumes_dir)
    first = _box_path(volumes_dir, args.box_a)
    second = _box_path(volumes_dir, args.box_b)
    for path in (first, second):
        if not path.is_file():
            raise SystemExit(f"盒 TAR 不存在：{path}")
    with tempfile.NamedTemporaryFile(dir=volumes_dir, suffix=".tar", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        shutil.copyfile(first, tmp_path)
        shutil.copyfile(second, first)
        shutil.copyfile(tmp_path, second)
    finally:
        tmp_path.unlink(missing_ok=True)
    print(f"exchanged contents of {first.name} <-> {second.name}")
    print("-> 重查这两个盒；旧盘点结论会在扫描/受理时被判定失效。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_replace = sub.add_parser("replace", help="用另一个 TAR 的字节替换某个盒")
    p_replace.add_argument("volumes_dir", help="卷目录，例如 volumes")
    p_replace.add_argument("box", help="被替换的盒号（TAR 文件名），例如 tape-a.tar")
    p_replace.add_argument("--with", dest="with_tar", required=True, help="来源 TAR 路径")
    p_replace.set_defaults(func=cmd_replace)

    p_exchange = sub.add_parser("exchange", help="交换两个盒的 TAR 内容")
    p_exchange.add_argument("volumes_dir", help="卷目录，例如 volumes")
    p_exchange.add_argument("box_a", help="盒号 A")
    p_exchange.add_argument("box_b", help="盒号 B")
    p_exchange.set_defaults(func=cmd_exchange)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
