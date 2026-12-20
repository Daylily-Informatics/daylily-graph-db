/* Object and lineage searches share a result table, each with its own API cursor. */
(() => {
  const objects = document.querySelector("#object-search");
  const lineage = document.querySelector("#lineage-search");
  const results = document.querySelector("#search-results");
  const status = results.querySelector("[role=status]");
  const rows = results.querySelector("tbody");
  const next = results.querySelector("#next-search");
  const nextLineage = results.querySelector("#next-lineage");
  let currentRequest = 0;

  const recall = document.querySelector("#recall-search");
  if (recall) {
    let recallSequence = 0;
    const identity = document.querySelector("#recall-identity");
    const message = document.querySelector("#recall-status");
    const table = document.querySelector("#recall-items");
    const evidence = document.querySelector("#recall-evidence");
    const body = table.querySelector("tbody");
    function clearRecall() {
      ++recallSequence;
      identity.hidden = table.hidden = evidence.hidden = true;
      identity.textContent = "";
      body.replaceChildren();
      evidence.querySelector("pre").textContent = "";
      message.className = "";
      message.textContent = "";
    }

    // Editing an input also invalidates any in-flight response, even if
    // the user has not submitted another query yet.
    recall.addEventListener("input", clearRecall);
    recall.addEventListener("change", clearRecall);
    recall.addEventListener("submit", async event => {
      event.preventDefault();
      clearRecall();
      const sequence = recallSequence;
      const input = new FormData(recall);
      message.textContent = "Requesting owner evidence…";
      try {
        const url = recall.dataset.api + "/" + encodeURIComponent(input.get("euid")) + "/run";
        const {query_euid, query_revision, result} = await TapdbApi.request(url, {
          expected_revision: Number(input.get("revision")),
          parameters: {mode: input.get("mode")}
        });
        if (sequence !== recallSequence) return;
        const {items, coverage, receipts, warnings, assertions, meta, returned} = result;
        identity.textContent = `Query ${query_euid} · Revision ${query_revision} · Mode ${meta.mode}`;
        if (coverage.complete) {
          message.textContent = "Complete within the requested scope. Total matches " + returned + ".";
        } else {
          message.className = "notice warning";
          message.textContent = "Incomplete coverage. Visible subtotal " + returned +
            ". The full impact is unknown. See owner coverage below.";
        }
        for (const item of items) {
          const row = body.insertRow();
          for (const field of ["service_id", "euid", "record_revision", "name", "depth"]) {
            row.insertCell().textContent = item[field] ?? "";
          }
        }
        evidence.querySelector("pre").textContent = JSON.stringify(
          {query_euid, query_revision, mode: meta.mode, coverage, receipts, warnings, assertions},
          null, 2
        );
        identity.hidden = evidence.hidden = false;
        table.hidden = !items.length;
      } catch (error) {
        if (sequence !== recallSequence) return;
        clearRecall();
        message.className = "notice warning";
        message.textContent = "Impact unavailable. " + error.message;
      }
    });
  }

  function display(data, combined) {
    results.querySelector("#depth-heading").hidden = !combined;
    for (const item of data.items) {
      const row = rows.insertRow();
      const link = document.createElement("a");
      link.href = results.dataset.objectUrl + encodeURIComponent(item.euid);
      link.textContent = item.euid;
      row.insertCell().append(link);
      row.insertCell().textContent = item.record_type;
      row.insertCell().textContent = item.name || "-";
      row.insertCell().textContent = [item.category, item.type, item.subtype].join("/");
      row.insertCell().textContent = item.bstatus || "-";
      if (combined) row.insertCell().textContent = item.depth;
    }
    const count = data.items.length;
    status.className = "";
    status.textContent = count ? `${count} results on this page.` : "No matching TapDB objects.";
    if (combined && data.traversal.truncated) {
      status.className = "notice warning";
      status.textContent += ` Traversal truncated by ${data.traversal.reason}. Results are partial.`;
    }
  }

  async function search(body) {
    const request = ++currentRequest;
    next.hidden = nextLineage.hidden = true;
    rows.replaceChildren();
    status.textContent = "Loading results…";
    try {
      let data;
      if (body) {
        data = await TapdbApi.request(lineage.action, body);
      } else {
        const api = new URL(objects.dataset.api, location.origin);
        api.search = location.search;
        const response = await fetch(api, {headers: {Accept: "application/json"}});
        data = await response.json();
        if (!response.ok) {
          throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail));
        }
      }
      if (request !== currentRequest) return;
      display(data, Boolean(body));
      const cursor = data.page.next_cursor;
      if (!cursor) return;
      if (body) {
        nextLineage.onclick = () => search({...body, cursor});
        nextLineage.hidden = false;
      } else {
        const url = new URL(location.href);
        url.searchParams.set("cursor", cursor);
        next.href = url.href;
        next.hidden = false;
      }
    } catch (error) {
      if (request === currentRequest) TapdbApi.notice(status, error.message, true);
    }
  }

  lineage.addEventListener("submit", event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(lineage));
    try {
      for (const key of ["max_depth", "max_nodes", "max_edges", "limit"]) {
        values[key] = Number(values[key]);
      }
      for (const key of ["filters", "relationship_types"]) values[key] = JSON.parse(values[key]);
      for (const key of ["category", "type", "subtype", "version", "bstatus"]) {
        if (values[key] === "") delete values[key];
      }
      void search(values);
    } catch (error) {
      ++currentRequest;
      next.hidden = nextLineage.hidden = true;
      rows.replaceChildren();
      TapdbApi.notice(status, error.message, true);
    }
  });
  void search();
})();
