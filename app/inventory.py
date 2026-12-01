"""Physical box inventory for returned tapes with possibly swapped labels.

The manifest (``volumes/manifest.json``) is the trusted *original* volume
registry: every original volume has a canonical whole-TAR SHA-256 and the
member layout used by the solver/executor.  Every ``*.tar`` file directly in
the volumes directory is a physical **box**, and its file name is the box
number (the sticker that may have been put on the wrong box).

A scan hashes the actual bytes of each box and matches the digest against the
manifest.  The resulting conclusion answers, for every box:

* which original volume it really contains (``recognized``),
* whether the digest is unknown to the manifest (``unknown``),
* whether the same original volume is found in more than one box
  (``duplicate`` -> recovery of that volume stays closed),
* whether the box label (file-name stem) disagrees with the recognized
  original volume (``label_mismatch`` -> the sticker is likely reversed).

Conclusions live in an :class:`InventoryStore` for the lifetime of the process.
They are only used to mount a box while its current bytes still match the
conclusion fingerprint.  A replacement observed while scanning a box, or a
different digest found when a run is accepted, invalidates **that box only**
and forces a re-scan; every other box keeps working.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import Catalog, CatalogVolume

BOX_SUFFIX = ".tar"

# Box state machine values exposed to the UI / API.
STATUS_PENDING = "pending"
STATUS_RECOGNIZED = "recognized"
STATUS_UNKNOWN = "unknown"
STATUS_RESCAN = "rescan_required"
STATUS_UNREADABLE = "unreadable"
STATUS_MISSING = "missing"

# Volume resolution states.
VOL_READY = "ready"
VOL_DUPLICATE = "duplicate"
VOL_UNMAPPED = "unmapped"
VOL_RESCAN = "box_rescan"


class InventoryError(RuntimeError):
    """Base class for inventory failures."""

    code = "inventory_error"
    http_status = 409

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        box_ids: tuple[str, ...] | list[str] = (),
        volume_id: str | None = None,
    ) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.box_ids = tuple(box_ids)
        self.volume_id = volume_id


class InventoryRequestError(InventoryError):
    """The scan request itself is invalid (bad box id / path)."""

    code = "bad_box"
    http_status = 400


class BoxChangedDuringScan(InventoryError):
    """A box was replaced while its scan was reading it."""

    code = "box_changed_during_scan"

    def __init__(self, box_id: str, message: str) -> None:
        super().__init__(message, code=self.code, box_ids=(box_id,))
        self.box_id = box_id


class InventoryBlocked(InventoryError):
    """Recovery cannot be accepted under the current inventory state."""


@dataclass
class BoxState:
    """Latest known state of one physical box (one ``*.tar`` file)."""

    box_id: str
    path: Path
    status: str = STATUS_PENDING
    size: int | None = None
    sha256: str | None = None
    observed_sha256: str | None = None
    mtime_ns: int | None = None
    ino: int | None = None
    scanned_at: float | None = None
    matched_volume_id: str | None = None
    matched_label: str | None = None
    current_match_volume_id: str | None = None
    duplicate: bool = False
    alert: str | None = None

    def to_public(self) -> dict[str, Any]:
        stem = self.box_id[: -len(BOX_SUFFIX)] if self.box_id.endswith(BOX_SUFFIX) else self.box_id
        label_mismatch = bool(
            self.status == STATUS_RECOGNIZED
            and self.matched_volume_id
            and stem
            and stem != self.matched_volume_id
        )
        return {
            "box_id": self.box_id,
            "size": self.size,
            "sha256": self.sha256,
            "short_sha": (self.sha256 or "")[:12],
            "observed_sha256": self.observed_sha256,
            "observed_short_sha": (self.observed_sha256 or "")[:12],
            "labeled_volume_id": stem,
            "matched_volume_id": self.matched_volume_id,
            "matched_label": self.matched_label,
            "current_match_volume_id": self.current_match_volume_id,
            "label_mismatch": label_mismatch,
            "duplicate": self.duplicate,
            "status": self.status,
            "scanned_at": self.scanned_at,
            "alert": self.alert,
        }


@dataclass(frozen=True)
class ExecutionResolution:
    """Resolved actual TAR paths for the original volumes of a run."""

    paths: dict[str, Path]
    box_ids: dict[str, str]
    inventory_active: bool


@dataclass
class InventorySnapshot:
    ever_scanned: bool
    scanned_at: float | None
    boxes: list[dict[str, Any]]
    volumes: list[dict[str, Any]]
    duplicate_volume_ids: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    inventory_manifest: bool = False

    def to_public(self) -> dict[str, Any]:
        return {
            "ever_scanned": self.ever_scanned,
            "scanned_at": self.scanned_at,
            "boxes": self.boxes,
            "volumes": self.volumes,
            "duplicate_volume_ids": self.duplicate_volume_ids,
            "alerts": self.alerts,
            "inventory_manifest": self.inventory_manifest,
        }


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _stat_fingerprint(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def hash_whole_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """SHA-256 over every byte of a box TAR."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


class InventoryStore:
    """Thread-safe, process-lifetime box inventory.

    All state mutations and the (small-sample) hashing are serialized with a
    re-entrant lock so a run acceptance cannot race a scan conclusion.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._lock = threading.RLock()
        self._boxes: dict[str, BoxState] = {}
        self._scan_attempts = 0

    # ------------------------------------------------------------------ paths
    def resolve_box_path(self, box_id: str) -> Path:
        name = str(box_id or "")
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or not name.endswith(BOX_SUFFIX)
        ):
            raise InventoryRequestError(
                f"盒号必须是 volumes 目录下的 {BOX_SUFFIX} 文件名，收到：{box_id!r}"
            )
        root = self.root.resolve()
        path = (self.root / name).resolve()
        if not _is_within(root, path):
            raise InventoryRequestError(f"盒号路径越界：{box_id!r}")
        return path

    def list_box_paths(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(
            (path for path in self.root.glob(f"*{BOX_SUFFIX}") if path.is_file()),
            key=lambda path: path.name,
        )

    @property
    def ever_scanned(self) -> bool:
        with self._lock:
            return self._scan_attempts > 0

    @staticmethod
    def _match_volume(catalog: Catalog, digest: str) -> CatalogVolume | None:
        return next(
            (volume for volume in catalog.volumes if volume.tar_sha256 == digest),
            None,
        )

    # ----------------------------------------------------------------- scan
    def scan_box(self, catalog: Catalog, box_id: str) -> BoxState:
        """Hash one box and commit its conclusion.

        Raises :class:`BoxChangedDuringScan` (and invalidates the previous
        conclusion) when the file fingerprint changes across the read.
        """
        with self._lock:
            path = self.resolve_box_path(box_id)
            try:
                before = _stat_fingerprint(path)
            except FileNotFoundError as exc:
                state = BoxState(
                    box_id=box_id,
                    path=path,
                    status=STATUS_MISSING,
                    alert=f"盒文件 {box_id} 不存在。",
                )
                self._boxes[box_id] = state
                raise InventoryRequestError(
                    f"盒 {box_id} 不存在。", code="box_missing", box_ids=(box_id,)
                ) from exc

            self._scan_attempts += 1
            try:
                digest = hash_whole_file(path)
            except OSError as exc:
                state = BoxState(
                    box_id=box_id,
                    path=path,
                    status=STATUS_UNREADABLE,
                    size=before[2],
                    ino=before[0],
                    mtime_ns=before[1],
                    alert=f"读取盒内容失败：{exc}",
                )
                self._boxes[box_id] = state
                raise InventoryError(
                    f"盒 {box_id} 无法读取：{exc}，请重查该盒。",
                    code="box_unreadable",
                    box_ids=(box_id,),
                ) from exc

            try:
                after = _stat_fingerprint(path)
            except FileNotFoundError:
                after = None

            if after is None or after != before:
                previous = self._boxes.get(box_id)
                state = BoxState(
                    box_id=box_id,
                    path=path,
                    status=STATUS_RESCAN,
                    size=after[2] if after else before[2],
                    sha256=digest,
                    mtime_ns=after[1] if after else before[1],
                    ino=after[0] if after else before[0],
                    scanned_at=time.time(),
                    matched_volume_id=(previous.matched_volume_id if previous else None),
                    matched_label=(previous.matched_label if previous else None),
                    alert=(
                        f"扫描 {box_id} 期间盒内容发生更换（文件指纹变化）；"
                        "本次结论作废，请重查该盒，旧结论不能用于挂载。"
                    ),
                )
                self._boxes[box_id] = state
                raise BoxChangedDuringScan(
                    box_id,
                    f"扫描盒 {box_id} 期间发现换盒：内容在读取过程中被替换，"
                    "已作废该盒旧结论，请重查此盒；其他盒照常可用。",
                )

            volume = self._match_volume(catalog, digest)
            state = BoxState(
                box_id=box_id,
                path=path,
                status=STATUS_RECOGNIZED if volume is not None else STATUS_UNKNOWN,
                size=before[2],
                sha256=digest,
                mtime_ns=before[1],
                ino=before[0],
                scanned_at=time.time(),
                matched_volume_id=volume.volume_id if volume else None,
                matched_label=volume.label if volume else None,
                alert=None,
            )
            self._boxes[box_id] = state
            return state

    def scan_all(self, catalog: Catalog) -> tuple[InventorySnapshot, list[dict[str, Any]], list[str]]:
        """Scan every ``*.tar`` box, committing each box independently."""
        scanned: list[dict[str, Any]] = []
        alerts: list[str] = []
        for path in self.list_box_paths():
            box_id = path.name
            try:
                state = self.scan_box(catalog, box_id)
            except BoxChangedDuringScan as exc:
                alerts.append(str(exc))
                state = self._boxes.get(box_id)
            except InventoryError as exc:
                alerts.append(str(exc))
                state = self._boxes.get(box_id)
            if state is not None:
                scanned.append(state.to_public())
        snapshot = self.snapshot(catalog)
        if alerts:
            snapshot.alerts.extend(alerts)
        return snapshot, scanned, alerts

    # -------------------------------------------------------------- snapshot
    def snapshot(self, catalog: Catalog) -> InventorySnapshot:
        with self._lock:
            return self._build_snapshot_locked(catalog)

    def _build_snapshot_locked(self, catalog: Catalog) -> InventorySnapshot:
        disk_paths = {path.name: path for path in self.list_box_paths()}
        box_ids = sorted(set(disk_paths) | set(self._boxes))

        # Which recognized boxes claim each original volume?
        matches: dict[str, list[BoxState]] = {}
        for state in self._boxes.values():
            if state.status == STATUS_RECOGNIZED and state.matched_volume_id:
                matches.setdefault(state.matched_volume_id, []).append(state)
        duplicate_boxes: set[str] = set()
        duplicate_volume_ids: list[str] = []
        for volume_id, states in matches.items():
            if len(states) >= 2:
                duplicate_volume_ids.append(volume_id)
                duplicate_boxes.update(state.box_id for state in states)

        boxes_public: list[dict[str, Any]] = []
        for box_id in box_ids:
            state = self._boxes.get(box_id)
            if state is None:
                path = disk_paths[box_id]
                try:
                    stat = path.stat()
                    size: int | None = stat.st_size
                except OSError:
                    size = None
                boxes_public.append(
                    {
                        "box_id": box_id,
                        "size": size,
                        "sha256": None,
                        "short_sha": "—",
                        "observed_sha256": None,
                        "observed_short_sha": "—",
                        "labeled_volume_id": (
                            box_id[: -len(BOX_SUFFIX)]
                            if box_id.endswith(BOX_SUFFIX)
                            else box_id
                        ),
                        "matched_volume_id": None,
                        "matched_label": None,
                        "current_match_volume_id": None,
                        "label_mismatch": False,
                        "duplicate": False,
                        "status": STATUS_PENDING,
                        "scanned_at": None,
                        "alert": None,
                    }
                )
            else:
                state.duplicate = box_id in duplicate_boxes
                public = state.to_public()
                # "贴反" only when the box number itself names a known original
                # volume but the bytes match a different one.  Extra boxes with
                # non-manifest names (e.g. a duplicate tape-d.tar) are reported
                # as duplicate/unknown, not as a reversed label.
                labeled_stem = public["labeled_volume_id"]
                public["label_mismatch"] = bool(
                    state.status == STATUS_RECOGNIZED
                    and state.matched_volume_id
                    and labeled_stem in catalog.volumes_by_id
                    and labeled_stem != state.matched_volume_id
                )
                boxes_public.append(public)

        volumes_public: list[dict[str, Any]] = []
        ready_map: dict[str, str] = {}
        for volume in catalog.volumes:
            states = sorted(
                matches.get(volume.volume_id, []), key=lambda item: item.box_id
            )
            box_ids_resolved = [item.box_id for item in states]
            if len(states) >= 2:
                resolution = VOL_DUPLICATE
            elif len(states) == 1:
                resolution = VOL_READY
                ready_map[volume.volume_id] = states[0].box_id
            else:
                stale = [
                    state
                    for state in self._boxes.values()
                    if state.status == STATUS_RESCAN
                    and (
                        state.matched_volume_id == volume.volume_id
                        or state.current_match_volume_id == volume.volume_id
                    )
                ]
                resolution = VOL_RESCAN if stale else VOL_UNMAPPED
            volumes_public.append(
                {
                    "volume_id": volume.volume_id,
                    "label": volume.label,
                    "description": volume.description,
                    "state": resolution,
                    "box_id": box_ids_resolved[0] if len(box_ids_resolved) == 1 else None,
                    "boxes": box_ids_resolved,
                }
            )

        scanned_times = [
            state.scanned_at
            for state in self._boxes.values()
            if state.scanned_at is not None
        ]
        return InventorySnapshot(
            ever_scanned=self._scan_attempts > 0,
            scanned_at=max(scanned_times) if scanned_times else None,
            boxes=boxes_public,
            volumes=volumes_public,
            duplicate_volume_ids=sorted(duplicate_volume_ids),
            inventory_manifest=bool(getattr(catalog, "inventory_mode", False)),
        )

    # --------------------------------------------------------- run acceptance
    def resolve_execution(
        self, catalog: Catalog, volume_ids: list[str]
    ) -> ExecutionResolution:
        """Map selected original volumes to the boxes that really hold them.

        In legacy mode (no inventory scan has ever run) the manifest-declared
        TAR paths are used, preserving the original catalog workflow.  In
        inventory mode every involved volume must have exactly one fresh
        conclusion; a changed box invalidates itself and raises.
        """
        with self._lock:
            unique_ids = list(dict.fromkeys(volume_ids))
            if self._scan_attempts == 0:
                if getattr(catalog, "inventory_mode", False):
                    raise InventoryBlocked(
                        "当前卷目录是退库盘点布局（盒号可能贴反或重复），"
                        "请先在恢复页执行“开始全盘盘点”，按整卷 SHA-256 对照原清单认卷后再恢复；"
                        "不能直接按 TAR 文件名（盒号）挂载。",
                        code="inventory_required",
                    )
                paths: dict[str, Path] = {}
                box_ids: dict[str, str] = {}
                for volume_id in unique_ids:
                    volume = catalog.volumes_by_id.get(volume_id)
                    if volume is None:
                        raise InventoryBlocked(
                            f"原清单中找不到卷 {volume_id}。",
                            code="unknown_volume",
                            volume_id=volume_id,
                        )
                    paths[volume_id] = volume.tar_path
                    box_ids[volume_id] = volume.tar_path.name
                return ExecutionResolution(paths=paths, box_ids=box_ids, inventory_active=False)

            snapshot = self._build_snapshot_locked(catalog)
            volume_by_id = {item["volume_id"]: item for item in snapshot.volumes}
            hash_index = {volume.tar_sha256: volume for volume in catalog.volumes}
            resolved_paths: dict[str, Path] = {}
            resolved_boxes: dict[str, str] = {}

            for volume_id in unique_ids:
                volume_public = volume_by_id.get(volume_id)
                volume = catalog.volumes_by_id.get(volume_id)
                label = volume.label if volume else volume_id
                if volume_public is None:
                    raise InventoryBlocked(
                        f"原清单中找不到卷 {volume_id}。",
                        code="unknown_volume",
                        volume_id=volume_id,
                    )
                state_name = volume_public["state"]
                if state_name == VOL_DUPLICATE:
                    boxes = "、".join(volume_public["boxes"])
                    raise InventoryBlocked(
                        f"原卷 {volume_id}（{label}）在多个盒中重复认出：{boxes}。"
                        "同一原卷重复出现在两盒时暂不开放该卷恢复。"
                        "请档案员重新贴标、移走多余盒，并重查相关盒。",
                        code="volume_duplicate",
                        volume_id=volume_id,
                        box_ids=volume_public["boxes"],
                    )
                if state_name == VOL_RESCAN:
                    stale_boxes = [
                        state.box_id
                        for state in self._boxes.values()
                        if state.status == STATUS_RESCAN
                        and (
                            state.matched_volume_id == volume_id
                            or state.current_match_volume_id == volume_id
                        )
                    ]
                    raise InventoryBlocked(
                        f"原卷 {volume_id}（{label}）对应的盒盘点结论已失效，"
                        f"请重查盒 {'、'.join(stale_boxes) or '相关盒'} 后再恢复；"
                        "不能沿用旧结论挂载。",
                        code="box_rescan_required",
                        volume_id=volume_id,
                        box_ids=stale_boxes,
                    )
                if state_name != VOL_READY or not volume_public.get("box_id"):
                    raise InventoryBlocked(
                        f"原卷 {volume_id}（{label}）尚未在盘点中唯一认到实际所在盒，"
                        "请先执行磁带盘点。",
                        code="volume_not_inventory",
                        volume_id=volume_id,
                    )

                box_id = volume_public["box_id"]
                box_state = self._boxes.get(box_id)
                if box_state is None or box_state.sha256 is None:
                    raise InventoryBlocked(
                        f"盒 {box_id} 没有可用的盘点结论，请重新盘点该盒。",
                        code="box_rescan_required",
                        volume_id=volume_id,
                        box_ids=(box_id,),
                    )

                # Acceptance-time freshness check: re-hash the box right now.
                try:
                    current_digest = hash_whole_file(box_state.path)
                except OSError as exc:
                    box_state.status = STATUS_UNREADABLE
                    box_state.alert = f"受理执行时读取盒失败：{exc}"
                    raise InventoryBlocked(
                        f"受理执行时无法读取盒 {box_id}：{exc}，请重查该盒。",
                        code="box_unreadable",
                        volume_id=volume_id,
                        box_ids=(box_id,),
                    ) from exc

                if current_digest != box_state.sha256:
                    current_volume = hash_index.get(current_digest)
                    old_volume_id = box_state.matched_volume_id
                    box_state.status = STATUS_RESCAN
                    box_state.observed_sha256 = current_digest
                    box_state.current_match_volume_id = (
                        current_volume.volume_id if current_volume is not None else None
                    )
                    box_state.alert = (
                        f"受理执行时发现 {box_id} 已换成另一卷；旧结论（{old_volume_id}）作废。"
                    )
                    if current_volume is not None:
                        now_text = (
                            f"当前内容按整卷哈希对应原卷 "
                            f"{current_volume.volume_id}（{current_volume.label}）"
                        )
                    else:
                        now_text = "当前内容不在原清单中（未知卷）"
                    raise InventoryBlocked(
                        f"受理执行时发现盒 {box_id} 内已换成另一卷：上次盘点认作原卷 "
                        f"{old_volume_id or '未知'}，{now_text}。"
                        "已作废该盒旧结论，不能用旧结论挂载；请重查该盒，其他盒照常可用。",
                        code="box_swapped",
                        volume_id=volume_id,
                        box_ids=(box_id,),
                    )

                resolved_paths[volume_id] = box_state.path
                resolved_boxes[volume_id] = box_id

            return ExecutionResolution(
                paths=resolved_paths,
                box_ids=resolved_boxes,
                inventory_active=True,
            )
