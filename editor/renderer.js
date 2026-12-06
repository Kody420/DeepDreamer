// The Renderer view: which computer runs previews and renders (this one, or another DeepDreamer on the network),
// and whether this computer shares its own renderer. The editor (index.html) and the setup page (setup.html) mount it.
const RendererPanel = (() => {
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const CSS = `.rr { display: grid; gap: 14px; max-width: 760px }
.rr h3 { margin: 0 0 4px; font-size: 15px }
.rr ul { list-style: none; margin: 6px 0; padding: 0; display: grid; gap: 4px }
.rr li { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; padding: 4px 0 }
.rr li .what { flex: 1; min-width: 200px }
.rr .form { display: flex; gap: 8px; flex-wrap: wrap; align-items: end; margin-top: 6px }
.rr label { display: grid; gap: 2px; font-size: 12.5px }
.rr input { font: inherit; padding: 4px 6px }
.rr .msg { color: #ff6b6b; margin: 0 }
.rr code { user-select: all }`;

  function mount({ root, token, share = true, onState }) {
    if (!document.getElementById("rr-css")) document.head.insertAdjacentHTML("beforeend", `<style id="rr-css">${CSS}</style>`);
    let s = null, busy = "", msg = "", addr = "", key = "";
    const call = async (path, body) => {
      const r = await fetch(path, body === undefined ? { headers: { "X-Token": token } }
        : { method: "POST", headers: { "X-Token": token, "Content-Type": "application/json" }, body: JSON.stringify(body) })
        .catch(() => { throw new Error("The editor isn't answering. Check that DeepDreamer.bat is still open."); });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || r.statusText);
      return j;
    };
    // reload = the page now talks to another renderer (its settings, videos and jobs)
    async function act(label, path, body, reload) {
      busy = label; msg = ""; draw();
      try { s = await call(path, body); if (reload) return location.reload(); } catch (e) { msg = e.message; }
      busy = ""; draw(); onState?.(s);
    }

    function draw() {
      if (!s) { root.innerHTML = `<div class="rr"><p class="msg" role="status">${esc(msg)}</p></div>`; return; }
      const dis = busy ? "disabled" : "", r = s.remote;
      const kind = f => [f.gpu ? "NVIDIA GPU" : "CPU only (slow)", f.busy && "rendering now", !f.ready && "still installing",
        !f.same && "different version: update it first"].filter(Boolean).join(" · ");
      const rows = [`<li><span class="what"><b>This computer</b> (${esc(s.name)})${s.installed ? "" : " · not installed yet"}</span>
        ${r ? `<button class="btn small" type="button" data-act="local" ${dis}>Use</button>` : "<b>in use</b>"}</li>`];
      if (r) rows.push(`<li><span class="what"><b>${esc(r.name)}</b> <code>${esc(r.url.slice(7))}</code></span><b>in use</b></li>`);
      for (const f of s.found.filter(f => !r || f.url !== r.url))
        rows.push(`<li><span class="what"><b>${esc(f.name)}</b> <code>${esc(f.url.slice(7))}</code> <span class="status">${esc(kind(f))}</span></span>
          <button class="btn small" type="button" data-act="pick" data-url="${esc(f.url.slice(7))}" ${dis}>Pick</button></li>`);
      const sharing = !share ? "" : s.serving
        ? `<p>Editors on other computers can render here. On that computer, open the Renderer view and connect to
           <code>${esc((s.addresses[0] || s.name) + ":" + s.port)}</code> with the key <code>${esc(s.key)}</code>.
           ${s.addresses.length > 1 ? `<br><span class="status">Other addresses of this computer: ${s.addresses.slice(1).map(a => `<code>${esc(a + ":" + s.port)}</code>`).join(", ")}</span>` : ""}</p>
           <button class="btn small" type="button" data-act="serve-off" ${dis}>Stop server</button>`
        : `<p class="status">Let editors on other computers in this network render here. Windows may ask whether Python may use the network:
           allow it for private networks. Anyone on the network who has the key can render here, so share it only on networks you trust.</p>
           <button class="btn small" type="button" data-act="serve-on" ${dis}>Start server</button>`;
      root.innerHTML = `<div class="rr">
        <section aria-labelledby="rr-h1"><h3 id="rr-h1">Render on</h3>
          <p class="status">Previews and renders run on the computer picked here. Its settings, start images, clips and finished videos are the ones you see and change.</p>
          <ul>${rows.join("")}</ul>
          <button class="btn small" type="button" data-act="find" ${dis}>${busy === "find" ? "Looking…" : "Find renderers"}</button>
          ${s.found.length || busy === "find" ? "" : `<span class="status">Start the server on the other computer first (in its Renderer view).</span>`}
          <div class="form">
            <label>Address<input id="rr-addr" value="${esc(addr)}" placeholder="192.168.1.20:8780" autocomplete="off" spellcheck="false"></label>
            <label>Key<input id="rr-key" value="${esc(key)}" placeholder="a1b2-c3d4-e5f6" autocomplete="off" spellcheck="false"></label>
            <button class="btn small primary" type="button" data-act="use" ${dis}>${busy === "use" ? "Connecting…" : "Connect"}</button>
          </div>
        </section>
        <p class="msg" role="status" aria-live="polite">${esc(msg)}</p>
        ${share ? `<section aria-labelledby="rr-h2"><h3 id="rr-h2">Share this computer</h3>${sharing}</section>` : ""}
      </div>`;
    }

    root.addEventListener("input", e => { if (e.target.id === "rr-addr") addr = e.target.value; if (e.target.id === "rr-key") key = e.target.value; });
    root.addEventListener("click", e => {
      const b = e.target.closest("button[data-act]"); if (!b || busy) return;
      const a = b.dataset.act;
      if (a === "pick") { addr = b.dataset.url; draw(); root.querySelector("#rr-key").focus(); }
      if (a === "find") act("find", "/api/renderer/find", {});
      if (a === "use") addr.trim() ? act("use", "/api/renderer/use", { address: addr, key }, true) : (msg = "Enter the renderer's address, or pick one above.", draw());
      if (a === "local") act("local", "/api/renderer/use", {}, true);
      if (a === "serve-on" || a === "serve-off") act(a, "/api/renderer/serve", { on: a === "serve-on" });
    });
    call("/api/renderer").then(j => { s = j; draw(); onState?.(s); }).catch(e => { msg = e.message; draw(); });
  }
  return { mount };
})();
