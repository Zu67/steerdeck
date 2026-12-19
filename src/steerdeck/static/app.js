const state = {
  snapshot: null,
  selected: "root",
  activeDirective: null,
};

const $ = (id) => document.getElementById(id);

function walk(node, acc = []) {
  acc.push(node);
  (node.children || []).forEach((child) => walk(child, acc));
  return acc;
}

function findNode(node, id) {
  if (!node) return null;
  if (node.id === id) return node;
  for (const child of node.children || []) {
    const found = findNode(child, id);
    if (found) return found;
  }
  return null;
}

function renderTree(node, depth = 0) {
  const selected = node.id === state.selected ? "active" : "";
  const child = depth ? "child" : "";
  const drift = (node.alerts || []).some((alert) => alert.level === "drift")
    ? `<div class="drift-flag">drift</div>`
    : "";
  const html = `
    <button class="node ${selected} ${child}" data-id="${node.id}">
      <div class="row">
        <span class="name"><span class="dot ${node.status}"></span>${escapeHtml(node.name)}</span>
        <span class="muted">${escapeHtml(node.status)}</span>
      </div>
      <div class="goal">${escapeHtml(node.goal || "")}</div>
      ${drift}
    </button>
  `;
  return html + (node.children || []).map((item) => renderTree(item, depth + 1)).join("");
}

function renderIntent(node) {
  $("node-name").textContent = node ? node.name : "Select a node";
  $("node-status").textContent = node ? node.status : "";
  $("node-activity").textContent = node ? node.current_activity || "" : "";
  $("goal").textContent = node ? node.goal || "" : "";
  $("alerts").innerHTML = (node?.alerts || [])
    .map((alert) => `<div class="alert ${alert.level}">${escapeHtml(alert.text)}</div>`)
    .join("");
  $("assumptions").innerHTML = listItems(node?.assumptions);
  $("decisions").innerHTML = (node?.decisions || [])
    .map((decision) => `<li>${escapeHtml(decision.text)}</li>`)
    .join("") || "<li class='muted'>None distilled yet.</li>";
  $("files").innerHTML = (node?.files_touched || [])
    .map((file) => `<li><code>${escapeHtml(file.action)}</code> ${escapeHtml(file.path)}</li>`)
    .join("") || "<li class='muted'>No files touched yet.</li>";
}

function listItems(items) {
  if (!items || !items.length) return "<li class='muted'>None distilled yet.</li>";
  return items.map((item) => `<li>${escapeHtml(item)}</li>`).join("");
}

function renderTargets(root) {
  const select = $("target");
  const current = select.value || state.selected;
  select.innerHTML = walk(root)
    .map((node) => `<option value="${node.id}">${escapeHtml(node.name)}</option>`)
    .join("");
  if ([...select.options].some((option) => option.value === current)) {
    select.value = current;
  }
}

function nodeName(nodeId) {
  const tree = state.snapshot && state.snapshot.tree;
  const node = tree ? findNode(tree.root, nodeId) : null;
  return node ? node.name : nodeId;
}

function openDirective(directiveId) {
  const item = ((state.snapshot && state.snapshot.directives) || []).find((entry) => entry.id === directiveId);
  if (item) renderReview(item);
}

function renderSupervisor(supervisor) {
  const debates = (supervisor && supervisor.debates) || [];
  $("supervisor").innerHTML = debates.length
    ? debates
        .slice()
        .reverse()
        .map((item) => {
          const escalated = item.outcome === "escalated" ? "escalated" : "";
          const badge = item.outcome === "escalated" ? `<span class="badge">needs engineer</span>` : "";
          return `<button type="button" class="history-item ${escalated}" data-directive="${escapeHtml(item.directive_id)}"><strong>${escapeHtml(item.outcome)}</strong> · ${escapeHtml(item.rule_id)} · ${escapeHtml(nodeName(item.node_id))} · sidecar ${escapeHtml(item.sidecar_verdict)} ${badge}<br>${escapeHtml(item.directive)}<div class="evidence">supervisor: ${escapeHtml(item.supervisor_argument)}</div><div class="evidence">sidecar: ${escapeHtml(item.sidecar_argument)}</div></button>`;
        })
        .join("")
    : "<div class='muted'>No supervisor debates yet.</div>";
  $("supervisor").querySelectorAll("[data-directive]").forEach((button) => {
    button.onclick = () => openDirective(button.dataset.directive);
  });
}

function renderHistory(directives) {
  $("history").innerHTML = (directives || [])
    .slice()
    .reverse()
    .map((item) => {
      const verdict = item.review ? item.review.verdict : "";
      const escalated =
        item.escalated && (item.status === "accepted" || item.status === "pushback" || item.status === "clarify")
          ? "escalated"
          : "";
      return `<button type="button" class="history-item ${escalated}" data-directive="${escapeHtml(item.id)}"><strong>${escapeHtml(item.status)}</strong> · ${escapeHtml(nodeName(item.target_node_id))} · ${escapeHtml(verdict)}<br>${escapeHtml(item.text)}</button>`;
    })
    .join("") || "<div class='muted'>No directives yet.</div>";
  $("history").querySelectorAll("[data-directive]").forEach((button) => {
    button.onclick = () => openDirective(button.dataset.directive);
  });
}

function renderReview(directive) {
  const box = $("review");
  if (!directive || !directive.review) {
    state.activeDirective = null;
    box.className = "review hidden";
    box.innerHTML = "";
    $("revise-box").classList.add("hidden");
    return;
  }
  state.activeDirective = directive;
  if ($("target") && directive.target_node_id) $("target").value = directive.target_node_id;
  const review = directive.review;
  const settled = directive.status === "settled" || directive.status === "withdrawn";
  const needsEngineer = directive.escalated && !settled;
  const evidence = (review.evidence || [])
    .map((item) => `<div class="evidence"><span>${escapeHtml(item.kind)}</span> ${escapeHtml(item.ref)}<br>${escapeHtml(item.quote)}</div>`)
    .join("");
  const citations = (review.citations || [])
    .map((item) => {
      const loc = item.line != null ? `${item.file}:${item.line}` : item.file;
      return `<div class="citation"><span class="loc">${escapeHtml(loc)}</span>\n${escapeHtml(item.excerpt || "")}</div>`;
    })
    .join("");
  const revision = review.suggested_directive || review.suggested_revision
    ? `<p class="muted">Suggested directive: ${escapeHtml(review.suggested_directive || review.suggested_revision)}</p>`
    : "";
  const actions = settled
    ? `<p class="settled-note">${directive.status === "settled" ? "Settled. The worker keeps running; the hook delivers this at the next safe point." : "Withdrawn."}</p>`
    : `<div class="actions">
        <button type="button" id="confirm">Confirm</button>
        <button type="button" class="secondary" id="revise">Revise</button>
        <button type="button" class="secondary" id="withdraw">Withdraw</button>
      </div>`;
  box.className = `review ${review.verdict}`;
  box.innerHTML = `
    <strong>${escapeHtml(directive.status === "settled" ? "settled" : review.verdict)}</strong>
    ${needsEngineer ? `<span class="badge">needs engineer</span>` : ""}
    <p class="directive-text">${escapeHtml(directive.text)}</p>
    <p>${escapeHtml(review.rationale || review.argument)}</p>
    ${citations || evidence}
    ${revision}
    ${actions}
  `;
  $("revise-box").classList.add("hidden");
  if (settled) return;
  $("confirm").onclick = async () => {
    const updated = await post(`/api/directives/${directive.id}/confirm`);
    if (updated) {
      renderReview(updated);
      $("directive").value = "";
    }
  };
  $("withdraw").onclick = async () => {
    const updated = await post(`/api/directives/${directive.id}/withdraw`);
    if (updated) {
      renderReview(null);
      $("directive").value = "";
    }
  };
  $("revise").onclick = () => {
    $("revise-box").classList.remove("hidden");
    $("revise-text").value = review.suggested_revision || directive.text;
    $("revise-text").focus();
  };
}

function applySnapshot(snapshot) {
  state.snapshot = snapshot;
  const tree = snapshot.tree;
  $("session-id").textContent = tree.session_id;
  $("sidecar").textContent = `sidecar: ${snapshot.sidecar}`;
  const demoBanner = $("demo-banner");
  if (demoBanner) {
    demoBanner.classList.toggle("hidden", !snapshot.demo);
  }
  $("live").textContent = snapshot.demo ? "offline demo" : "live";
  $("live").classList.toggle("demo", !!snapshot.demo);
  $("tree").innerHTML = renderTree(tree.root);
  $("tree").querySelectorAll(".node").forEach((button) => {
    button.onclick = () => {
      state.selected = button.dataset.id;
      $("target").value = button.dataset.id;
      applySnapshot(state.snapshot);
    };
  });
  const node = findNode(tree.root, state.selected) || tree.root;
  state.selected = node.id;
  renderIntent(node);
  renderTargets(tree.root);
  renderHistory(snapshot.directives);
  renderSupervisor(snapshot.supervisor);
  if (state.activeDirective) {
    const latest = (snapshot.directives || []).find((item) => item.id === state.activeDirective.id);
    if (latest && latest.status !== state.activeDirective.status) {
      renderReview(latest.status === "withdrawn" ? null : latest);
    }
  } else {
    const open = (snapshot.directives || []).find(
      (item) =>
        item.escalated && (item.status === "accepted" || item.status === "pushback" || item.status === "clarify")
    );
    if (open) renderReview(open);
  }
}

async function post(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await response.json();
  if (!response.ok) {
    alert(data.error || "request failed");
    return null;
  }
  return data;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

$("submit").onclick = async () => {
  const text = $("directive").value.trim();
  if (!text) return;
  const directive = await post("/api/directives", {
    target: $("target").value,
    text,
  });
  if (directive) renderReview(directive);
};

$("revise-submit").onclick = async () => {
  if (!state.activeDirective) return;
  const next = $("revise-text").value.trim();
  if (!next) return;
  const updated = await post(`/api/directives/${state.activeDirective.id}/revise`, { text: next });
  if (updated) {
    $("directive").value = next;
    renderReview(updated);
  }
};

const source = new EventSource("/api/events");
source.onmessage = (event) => {
  $("live").textContent = "live";
  applySnapshot(JSON.parse(event.data));
};
source.onerror = () => {
  $("live").textContent = "reconnecting";
};
