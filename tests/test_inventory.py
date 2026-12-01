"""Tests for the returned-tapes box inventory feature.

The scenario built by ``scripts.build_sample_volumes.build_inventory_scenario``
contains:

* ``tape-a.tar`` actually holding canonical volume tape-b and vice versa
  (the swapped-label pair),
* ``tape-c.tar`` and ``tape-d.tar`` both holding canonical tape-c (duplicate),
* ``tape-x.tar`` a foreign TAR whose hash matches no manifest volume (unknown).
"""

from __future__ import annotations

import hashlib
import shutil

import pytest

from scripts.build_sample_volumes import build_inventory_scenario, build_volumes

DESIGN_ID = "tape-a:atlas/design.md"
MODEL_ID = "tape-b:atlas/model.step"
REPORT_ID = "tape-c:atlas/report.pdf"
A_B_IDS = [
    "tape-a:atlas/design.md",
    "tape-a:atlas/drawing.dxf",
    "tape-a:shared/glossary.txt",
    "tape-b:atlas/model.step",
    "tape-b:shared/logo.png",
    "tape-b:legacy/runbook.pdf",
]


@pytest.fixture()
def scenario_dir(tmp_path):
    dest = tmp_path / "boxes"
    build_inventory_scenario(dest, quiet=True)
    return dest


@pytest.fixture()
def inv_app(scenario_dir):
    from app import create_app

    application = create_app(volumes_dir=scenario_dir, testing=True)
    yield application


@pytest.fixture()
def inv_client(inv_app):
    return inv_app.test_client()


def _plan_and_run(client, order, *, staging=262_144, max_mounts=4, **run_extra):
    plan_response = client.post(
        "/api/plan",
        json={"order": order, "staging_limit": staging, "max_mounts": max_mounts},
    )
    assert plan_response.status_code == 200, plan_response.get_data(as_text=True)
    plan_payload = plan_response.get_json()
    assert plan_payload["feasible"] is True, plan_payload
    run_response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_payload["plan"],
            "staging_limit": staging,
            "max_mounts": max_mounts,
            **run_extra,
        },
    )
    return plan_payload, run_response


# ---------------------------------------------------------------- builder
def test_inventory_scenario_has_swapped_duplicate_and_unknown(scenario_dir):
    import json

    manifest = json.loads((scenario_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["inventory_mode"] is True
    expected = {v["volume_id"]: v["tar_sha256"] for v in manifest["volumes"]}

    def digest(name):
        return hashlib.sha256((scenario_dir / name).read_bytes()).hexdigest()

    assert digest("tape-a.tar") == expected["tape-b"]   # sticker A holds B
    assert digest("tape-b.tar") == expected["tape-a"]   # sticker B holds A
    assert digest("tape-c.tar") == expected["tape-c"]
    assert digest("tape-d.tar") == expected["tape-c"]   # duplicate C
    assert digest("tape-x.tar") not in expected.values()  # unknown box


def test_index_page_renders_inventory_entry(inv_client):
    response = inv_client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "inventory-panel" in html
    assert "开始全盘盘点" in html
    assert "INVENTORY_DATA" in html
    # Original file identifiers remain server-rendered.
    assert "atlas/design.md" in html


# ------------------------------------------------------------- scan results
def test_inventory_pending_before_any_scan(inv_client):
    payload = inv_client.get("/api/inventory").get_json()
    assert payload["ever_scanned"] is False
    assert payload["inventory_manifest"] is True
    assert len(payload["boxes"]) == 5
    assert all(box["status"] == "pending" for box in payload["boxes"])
    assert {v["volume_id"] for v in payload["volumes"]} == {"tape-a", "tape-b", "tape-c"}


def test_inventory_manifest_requires_scan_before_run(inv_client):
    """The swapped/duplicate sample must not fall back to file-name mounting."""
    plan_response = inv_client.post(
        "/api/plan",
        json={"order": [DESIGN_ID], "staging_limit": 262_144, "max_mounts": 4},
    )
    plan = plan_response.get_json()["plan"]
    run = inv_client.post(
        "/api/run",
        json={
            "order": [DESIGN_ID],
            "plan": plan,
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert run.status_code == 409
    body = run.get_json()
    assert body["reason"] == "inventory_required"
    assert "盘点" in body["error"]


def test_canonical_manifest_not_flagged_inventory(client):
    payload = client.get("/api/inventory").get_json()
    assert payload["inventory_manifest"] is False
    assert payload["ever_scanned"] is False


def test_scan_all_recognizes_swapped_pair_duplicate_and_unknown(inv_client):
    response = inv_client.post("/api/inventory/scan", json={})
    assert response.status_code == 200
    snap = response.get_json()
    assert snap["ever_scanned"] is True

    boxes = {box["box_id"]: box for box in snap["boxes"]}
    assert boxes["tape-a.tar"]["status"] == "recognized"
    assert boxes["tape-a.tar"]["matched_volume_id"] == "tape-b"
    assert boxes["tape-a.tar"]["label_mismatch"] is True
    assert boxes["tape-a.tar"]["duplicate"] is False

    assert boxes["tape-b.tar"]["matched_volume_id"] == "tape-a"
    assert boxes["tape-b.tar"]["label_mismatch"] is True

    assert boxes["tape-c.tar"]["matched_volume_id"] == "tape-c"
    assert boxes["tape-c.tar"]["label_mismatch"] is False
    assert boxes["tape-c.tar"]["duplicate"] is True

    assert boxes["tape-d.tar"]["matched_volume_id"] == "tape-c"
    assert boxes["tape-d.tar"]["duplicate"] is True
    # tape-d is not a manifest volume number, so it is a duplicate, not a
    # reversed-label box.
    assert boxes["tape-d.tar"]["label_mismatch"] is False

    assert boxes["tape-x.tar"]["status"] == "unknown"
    assert boxes["tape-x.tar"]["matched_volume_id"] is None

    volumes = {v["volume_id"]: v for v in snap["volumes"]}
    assert volumes["tape-a"]["state"] == "ready"
    assert volumes["tape-a"]["box_id"] == "tape-b.tar"
    assert volumes["tape-b"]["state"] == "ready"
    assert volumes["tape-b"]["box_id"] == "tape-a.tar"
    assert volumes["tape-c"]["state"] == "duplicate"
    assert set(volumes["tape-c"]["boxes"]) == {"tape-c.tar", "tape-d.tar"}
    assert snap["duplicate_volume_ids"] == ["tape-c"]


def test_inventory_results_persist_across_requests(inv_client):
    assert inv_client.get("/api/inventory").get_json()["ever_scanned"] is False
    response = inv_client.post(
        "/api/inventory/scan", json={"box_id": "tape-a.tar"}
    )
    assert response.status_code == 200
    snapshot = inv_client.get("/api/inventory").get_json()
    assert snapshot["ever_scanned"] is True
    # Only the scanned box has a conclusion; tape-b.tar (unscanned) is pending.
    boxes = {b["box_id"]: b for b in snapshot["boxes"]}
    assert boxes["tape-a.tar"]["status"] == "recognized"
    assert boxes["tape-b.tar"]["status"] == "pending"


def test_scan_rejects_traversal_and_missing_box(inv_client):
    bad = inv_client.post("/api/inventory/scan", json={"box_id": "../manifest.json"})
    assert bad.status_code == 400
    missing = inv_client.post("/api/inventory/scan", json={"box_id": "nope.tar"})
    assert missing.status_code == 400


# ------------------------------------------------------------- recovery
def test_duplicate_volume_run_is_rejected(inv_client):
    inv_client.post("/api/inventory/scan", json={})
    _, run_response = _plan_and_run(inv_client, [REPORT_ID])
    # The helper asserts plan feasibility; the run must be blocked at
    # acceptance with HTTP 409.
    assert run_response.status_code == 409
    body = run_response.get_json()
    assert body["reason"] == "volume_duplicate"
    assert set(body["rescan_boxes"]) == {"tape-c.tar", "tape-d.tar"}
    assert "重复" in body["error"]


def test_swapped_volumes_recover_from_actual_boxes(inv_client, inv_app):
    inv_client.post("/api/inventory/scan", json={})
    plan_payload, run_response = _plan_and_run(inv_client, A_B_IDS)
    assert run_response.status_code == 200, run_response.get_data(as_text=True)
    record = run_response.get_json()
    assert record["status"] == "delivered"
    assert [item["name"] for item in record["delivered"]] == [
        "atlas/design.md",
        "atlas/drawing.dxf",
        "shared/glossary.txt",
        "atlas/model.step",
        "shared/logo.png",
        "legacy/runbook.pdf",
    ]

    catalog = inv_app.extensions["catalog_store"].get()
    for index, file_id in enumerate(A_B_IDS):
        download = inv_client.get(f"/download/{record['run_id']}/{index}")
        assert download.status_code == 200
        expected = catalog.files_by_id[file_id]
        assert hashlib.sha256(download.data).hexdigest() == expected.sha256
        assert len(download.data) == expected.size

    mounts = [step for step in record["steps"] if step["type"] == "mount"]
    by_volume = {step["volume_id"]: step for step in mounts}
    assert by_volume["tape-a"]["box_id"] == "tape-b.tar"
    assert by_volume["tape-b"]["box_id"] == "tape-a.tar"
    # The plan response carries the same box map.
    assert plan_payload["box_map"] == {"tape-a": "tape-b.tar", "tape-b": "tape-a.tar"}


def test_partial_scan_keeps_recognized_tape_recoverable(inv_client):
    # Scan only the box that physically holds tape-a.
    scan = inv_client.post("/api/inventory/scan", json={"box_id": "tape-b.tar"})
    assert scan.status_code == 200
    snapshot = scan.get_json()["snapshot"]
    tape_a = next(v for v in snapshot["volumes"] if v["volume_id"] == "tape-a")
    assert tape_a["state"] == "ready"

    _, run_ok = _plan_and_run(inv_client, [DESIGN_ID])
    assert run_ok.status_code == 200
    assert run_ok.get_json()["status"] == "delivered"

    # tape-b's actual box (tape-a.tar) has not been scanned yet.
    plan_response = inv_client.post(
        "/api/plan",
        json={"order": [MODEL_ID], "staging_limit": 262_144, "max_mounts": 4},
    )
    plan = plan_response.get_json()["plan"]
    run_blocked = inv_client.post(
        "/api/run",
        json={
            "order": [MODEL_ID],
            "plan": plan,
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert run_blocked.status_code == 409
    assert run_blocked.get_json()["reason"] == "volume_not_inventory"


def test_canonical_layout_scan_then_legacy_style_run(client):
    """The original clean fixture also works once an inventory scan is done."""
    scan = client.post("/api/inventory/scan", json={})
    assert scan.status_code == 200
    order = [DESIGN_ID]  # fixture ids are the same in the canonical builder
    _, run_response = _plan_and_run(client, order)
    assert run_response.status_code == 200
    assert run_response.get_json()["status"] == "delivered"


def test_executor_uses_box_path_override(inv_app, scenario_dir):
    """Direct executor contract: box_paths wins over the manifest tar path."""
    from app.executor import execute_plan
    from app.solver import PlanItem, solve

    catalog = inv_app.extensions["catalog_store"].get()
    item = catalog.files_by_id[DESIGN_ID]
    # In inventory mode the catalog path for tape-a is the mislabeled
    # tape-a.tar which actually holds tape-b bytes; the override points at
    # tape-b.tar where canonical tape-a really lives.
    assert catalog.volumes_by_id["tape-a"].tar_path.name == "tape-a.tar"
    plan_item = PlanItem(
        index=0,
        file_id=item.file_id,
        name=item.name,
        volume_id=item.volume_id,
        volume_label=item.volume_label,
        offset=item.offset,
        size=item.size,
        sha256=item.sha256,
    )
    plan = solve([plan_item], 262_144)["plan"]
    record = execute_plan(
        catalog=catalog,
        plan=plan,
        selected=[item],
        staging_limit=262_144,
        max_mounts=2,
        box_paths={"tape-a": scenario_dir / "tape-b.tar"},
        box_ids={"tape-a": "tape-b.tar"},
    )
    assert record.status == "delivered"
    delivered = record.delivered[item.file_id]
    assert hashlib.sha256(delivered.data).hexdigest() == item.sha256
    mount = next(step for step in record.steps if step["type"] == "mount")
    assert mount["box_id"] == "tape-b.tar"


# ------------------------------------------------------------- swaps
def test_run_acceptance_detects_late_box_swap_and_keeps_others(
    inv_client, scenario_dir, tmp_path
):
    inv_client.post("/api/inventory/scan", json={})
    order_a = [DESIGN_ID]
    plan_a = inv_client.post(
        "/api/plan",
        json={"order": order_a, "staging_limit": 262_144, "max_mounts": 4},
    ).get_json()["plan"]

    # Simulate a box swap after the scan: tape-b.tar (which held A) is
    # replaced with the bytes currently in tape-a.tar (which hold B).
    shutil.copyfile(scenario_dir / "tape-a.tar", scenario_dir / "tape-b.tar")

    run = inv_client.post(
        "/api/run",
        json={
            "order": order_a,
            "plan": plan_a,
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert run.status_code == 409
    body = run.get_json()
    assert body["reason"] == "box_swapped"
    assert body["rescan_boxes"] == ["tape-b.tar"]
    assert "重查" in body["error"]
    assert "tape-b" in body["error"]  # it now matches original volume tape-b

    # The store invalidated only that box.
    snap = inv_client.get("/api/inventory").get_json()
    box_b = next(b for b in snap["boxes"] if b["box_id"] == "tape-b.tar")
    assert box_b["status"] == "rescan_required"
    assert box_b["current_match_volume_id"] == "tape-b"
    vol_a = next(v for v in snap["volumes"] if v["volume_id"] == "tape-a")
    assert vol_a["state"] == "box_rescan"

    # Other boxes are unaffected: original tape-b still lives in tape-a.tar.
    order_b = [MODEL_ID]
    plan_b = inv_client.post(
        "/api/plan",
        json={"order": order_b, "staging_limit": 262_144, "max_mounts": 4},
    ).get_json()["plan"]
    run_b = inv_client.post(
        "/api/run",
        json={
            "order": order_b,
            "plan": plan_b,
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert run_b.status_code == 200, run_b.get_data(as_text=True)
    assert run_b.get_json()["status"] == "delivered"

    # Re-scanning the swapped box recognizes its new contents (now a duplicate
    # of tape-b alongside tape-a.tar).
    rescan = inv_client.post(
        "/api/inventory/scan", json={"box_id": "tape-b.tar"}
    )
    assert rescan.status_code == 200
    resnap = rescan.get_json()["snapshot"]
    box_b2 = next(b for b in resnap["boxes"] if b["box_id"] == "tape-b.tar")
    assert box_b2["status"] == "recognized"
    assert box_b2["matched_volume_id"] == "tape-b"
    assert box_b2["duplicate"] is True
    vol_b = next(v for v in resnap["volumes"] if v["volume_id"] == "tape-b")
    assert vol_b["state"] == "duplicate"

    # Restore canonical A bytes into tape-b.tar, re-scan, recovery works again.
    canonical = tmp_path / "canonical"
    build_volumes(canonical, quiet=True)
    shutil.copyfile(canonical / "tape-a.tar", scenario_dir / "tape-b.tar")
    assert inv_client.post(
        "/api/inventory/scan", json={"box_id": "tape-b.tar"}
    ).status_code == 200
    _, restored_run = _plan_and_run(inv_client, order_a)
    assert restored_run.status_code == 200
    assert restored_run.get_json()["status"] == "delivered"


def test_mid_scan_replacement_invalidates_old_conclusion(
    inv_app, scenario_dir, monkeypatch
):
    import app.inventory as inventory_module

    store = inv_app.extensions["inventory_store"]
    catalog = inv_app.extensions["catalog_store"].get()
    store.scan_all(catalog)

    snapshot = store.snapshot(catalog)
    vol_a = next(v for v in snapshot.volumes if v["volume_id"] == "tape-a")
    assert vol_a["state"] == "ready" and vol_a["box_id"] == "tape-b.tar"

    real_hash = inventory_module.hash_whole_file

    def hash_and_swap(path):
        # Deterministically emulate a replacement landing while the box is
        # being hashed: overwrite the box with different bytes/size.
        shutil.copyfile(scenario_dir / "tape-c.tar", path)
        return "0" * 64  # digest of the bytes the scan started reading

    monkeypatch.setattr(inventory_module, "hash_whole_file", hash_and_swap)
    with pytest.raises(inventory_module.BoxChangedDuringScan):
        store.scan_box(catalog, "tape-b.tar")
    monkeypatch.setattr(inventory_module, "hash_whole_file", real_hash)

    snapshot = store.snapshot(catalog)
    box_b = next(b for b in snapshot.boxes if b["box_id"] == "tape-b.tar")
    assert box_b["status"] == "rescan_required"
    vol_a = next(v for v in snapshot.volumes if v["volume_id"] == "tape-a")
    assert vol_a["state"] == "box_rescan"
    # The other swapped box still has its conclusion.
    vol_b = next(v for v in snapshot.volumes if v["volume_id"] == "tape-b")
    assert vol_b["state"] == "ready" and vol_b["box_id"] == "tape-a.tar"

    with pytest.raises(inventory_module.InventoryBlocked) as exc_info:
        store.resolve_execution(catalog, ["tape-a"])
    assert exc_info.value.code == "box_rescan_required"

    resolution = store.resolve_execution(catalog, ["tape-b"])
    assert resolution.paths["tape-b"] == scenario_dir / "tape-a.tar"
