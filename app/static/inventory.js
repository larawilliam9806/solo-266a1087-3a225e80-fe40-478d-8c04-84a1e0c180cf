/* Tape inventory panel: scan box TARs, match whole-volume SHA-256 against
 * the original manifest, and expose the box -> original-volume mapping to
 * the recovery UI through the `inventory:snapshot` document event. */
(function () {
  "use strict";

  const panel = document.getElementById("inventory-panel");
  if (!panel) return;

  const rowsEl = document.getElementById("inventory-rows");
  const summaryEl = document.getElementById("inventory-summary");
  const alertsEl = document.getElementById("inventory-alerts");
  const scanAllBtn = document.getElementById("inventory-scan-all");
  const refreshBtn = document.getElementById("inventory-refresh");

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    try {
      return new Date(Number(ts) * 1000).toLocaleString("zh-CN", { hour12: false });
    } catch (err) {
      return "—";
    }
  }

  function statusBadge(box) {
    const status = box.status || "pending";
    if (status === "pending") {
      return '<span class="badge inv-pending">未盘点</span>';
    }
    if (status === "rescan_required") {
      return '<span class="badge inv-rescan" title="' + escapeHtml(box.alert || "") + '">需重查</span>';
    }
    if (status === "unreadable" || status === "missing") {
      return '<span class="badge inv-rescan">' + (status === "missing" ? "盒缺失" : "无法读取") + "</span>";
    }
    if (status === "unknown") {
      return '<span class="badge inv-unknown">未知盒</span>';
    }
    // recognized
    const parts = [];
    if (box.duplicate) parts.push('<span class="badge inv-dup">重复</span>');
    if (box.label_mismatch) parts.push('<span class="badge inv-mismatch">贴反</span>');
    if (!box.duplicate && !box.label_mismatch) {
      parts.push('<span class="badge inv-ok">认卷一致</span>');
    }
    return parts.join(" ");
  }

  function matchedCell(box) {
    if (box.status === "recognized" && box.matched_volume_id) {
      let html = '<span class="mono inv-volume-id">' + escapeHtml(box.matched_volume_id) + "</span>";
      if (box.matched_label) {
        html += '<span class="inv-label">' + escapeHtml(box.matched_label) + "</span>";
      }
      if (box.label_mismatch) {
        html += '<span class="inv-warn-text">盒号 ' + escapeHtml(box.labeled_volume_id) +
          " 与原卷号不符，需重新贴标</span>";
      }
      if (box.duplicate) {
        html += '<span class="inv-warn-text">该原卷在多个盒中出现，恢复暂不开放</span>';
      }
      return html;
    }
    if (box.status === "rescan_required") {
      if (box.current_match_volume_id) {
        return '<span class="inv-warn-text">现内容似为原卷 ' +
          escapeHtml(box.current_match_volume_id) + "，请重查确认</span>";
      }
      if (box.observed_sha256) {
        return '<span class="inv-warn-text">盒内已更换，旧结论已作废</span>';
      }
      return '<span class="inv-warn-text">结论失效，请重新盘点</span>';
    }
    if (box.status === "unknown") {
      return '<span class="inv-warn-text">原清单中没有匹配的整卷哈希</span>';
    }
    return '<span class="inv-muted">—</span>';
  }

  function renderAlerts(alerts) {
    const list = (alerts || []).filter(Boolean);
    if (!list.length) {
      alertsEl.innerHTML = "";
      return;
    }
    alertsEl.innerHTML = list
      .map((msg) => '<div class="inv-alert-item">⚠ ' + escapeHtml(msg) + "</div>")
      .join("");
  }

  function renderSummary(snap) {
    const boxes = snap.boxes || [];
    const recognized = boxes.filter((b) => b.status === "recognized");
    const uniqueReady = (snap.volumes || []).filter((v) => v.state === "ready");
    const duplicates = (snap.volumes || []).filter((v) => v.state === "duplicate");
    const unknown = boxes.filter((b) => b.status === "unknown");
    const rescan = boxes.filter((b) => b.status === "rescan_required" || b.status === "unreadable" || b.status === "missing");
    const pending = boxes.filter((b) => b.status === "pending");

    if (!snap.ever_scanned) {
      summaryEl.textContent = "共发现 " + boxes.length + " 个盒，尚未盘点；点击“开始全盘盘点”读取各盒整卷 SHA-256。" +
        (snap.inventory_manifest ? " 当前为贴反/重复盘点样例，盘点认卷前恢复入口保持锁定。" : "");
      return;
    }
    const parts = [
      "盒 " + boxes.length + " 个",
      "唯一认卷 " + uniqueReady.length + " 卷（可恢复）",
    ];
    if (duplicates.length) parts.push("重复原卷 " + duplicates.length + " 卷（暂不恢复）");
    if (unknown.length) parts.push("未知盒 " + unknown.length + " 个");
    if (rescan.length) parts.push("待重查盒 " + rescan.length + " 个");
    if (pending.length) parts.push("未盘点 " + pending.length + " 个");
    summaryEl.textContent = parts.join(" · ");
  }

  function render(snap, extraAlerts) {
    if (!snap) return;
    window.INVENTORY_SNAPSHOT = snap;
    document.dispatchEvent(new CustomEvent("inventory:snapshot", { detail: snap }));
    renderSummary(snap);
    renderAlerts((snap.alerts || []).concat(extraAlerts || []));

    const boxes = snap.boxes || [];
    if (!boxes.length) {
      rowsEl.innerHTML = '<tr><td colspan="6" class="empty">volumes 目录下没有找到 *.tar 盒文件。</td></tr>';
      return;
    }
    rowsEl.innerHTML = boxes
      .map((box) => {
        const sha = box.sha256
          ? '<span class="mono" title="' + escapeHtml(box.sha256) + '">' + escapeHtml(box.short_sha) + "</span>"
          : (box.observed_sha256
            ? '<span class="mono inv-warn-text" title="' + escapeHtml(box.observed_sha256) + '">' +
              escapeHtml(box.observed_short_sha || "…") + "（新）</span>"
            : '<span class="inv-muted">—</span>');
        const rescanDisabled = false;
        return (
          '<tr class="inv-row inv-row-' + escapeHtml(box.status) + (box.duplicate ? " inv-row-dup" : "") + '">' +
          '<td><span class="mono inv-box-id">' + escapeHtml(box.box_id) + "</span></td>" +
          "<td>" + sha + "</td>" +
          "<td>" + matchedCell(box) + "</td>" +
          "<td>" + statusBadge(box) + "</td>" +
          '<td class="inv-time">' + fmtTime(box.scanned_at) + "</td>" +
          '<td><button type="button" class="add-btn ghost-btn" data-rescan="' +
            escapeHtml(box.box_id) + '"' + (rescanDisabled ? " disabled" : "") + ">重扫</button></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  async function fetchInventory() {
    try {
      const response = await fetch("/api/inventory", { headers: { Accept: "application/json" } });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data) {
        renderAlerts(["无法读取盘点结果（HTTP " + response.status + "）。"]);
        return;
      }
      render(data);
    } catch (err) {
      renderAlerts(["盘点状态请求失败：" + err.message]);
    }
  }

  async function postScan(body, btn) {
    if (btn) {
      btn.disabled = true;
      const original = btn.textContent;
      btn.textContent = "扫描中…";
      try {
        return await doPostScan(body);
      } finally {
        btn.disabled = false;
        btn.textContent = original;
      }
    }
    return doPostScan(body);
  }

  async function doPostScan(body) {
    const response = await fetch("/api/inventory/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await response.json().catch(() => null);
    if (response.status === 409 && data && data.snapshot) {
      render(data.snapshot, [data.error || "该盒扫描期间发现换盒，请重查。"]);
      return;
    }
    if (!response.ok || !data) {
      renderAlerts([(data && data.error) || "盘点请求失败（HTTP " + response.status + "）。"]);
      if (data && data.snapshot) render(data.snapshot);
      return;
    }
    render(data, data.alerts || []);
  }

  scanAllBtn.addEventListener("click", () => {
    scanAllBtn.disabled = true;
    const original = scanAllBtn.textContent;
    scanAllBtn.textContent = "全盘扫描中…";
    postScan({}, null).finally(() => {
      scanAllBtn.disabled = false;
      scanAllBtn.textContent = original;
    });
  });

  refreshBtn.addEventListener("click", fetchInventory);

  rowsEl.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-rescan]");
    if (!btn) return;
    const boxId = btn.dataset.rescan;
    postScan({ box_id: boxId }, btn);
  });

  // The recovery page asks us to refresh after a run-time swap rejection.
  document.addEventListener("tape:inventory-refresh", fetchInventory);

  // First paint from server-rendered state, then sync with the process store.
  if (window.INVENTORY_DATA) render(window.INVENTORY_DATA);
  fetchInventory();
})();
