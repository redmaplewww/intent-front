const $ = s => document.querySelector(s);
const query = new URLSearchParams(location.search);
export const compact = ["sidecar","capsule"].includes(query.get("mode"));
export const previewMode = query.get("mode") === "preview";
const native = () => window.pywebview?.api;
function controls() {
  $("#collapse").hidden = $("#quit").hidden = !native();
}
window.switchSidecarMode = mode => {
  if (!["capsule","sidecar"].includes(mode)) return;
  document.body.dataset.mode = mode;
  history.replaceState(null, "", "/?mode=" + mode);
  controls();
  document.dispatchEvent(new Event("sidecar-mode"));
  const login = $("#login");
  if (mode === "sidecar" && login.dataset.pending) {
    delete login.dataset.pending;
    if (!login.open) login.showModal();
  }
};
if (compact) window.switchSidecarMode(query.get("mode"));
window.addEventListener("pywebviewready", controls);
$("#capsule").onclick = () => native() ? native().toggle_drawer() : window.switchSidecarMode("sidecar");
$("#collapse").onclick = () => native()?.collapse();
$("#quit").onclick = () => native()?.quit();
$("#side-settings").onclick = () => $("#config-button").click();
if (previewMode) document.body.dataset.mode = "preview";

export async function openPreview(sid, version) {
  const url = location.origin + "/?mode=preview&session=" + encodeURIComponent(sid) + "&version=" + version;
  if (native()) await native().open_in_browser(url);
  else window.open(url, "_blank", "noopener");
}

export async function renderPreview(token) {
  const sid = encodeURIComponent(query.get("session") || ""), version = Number(query.get("version"));
  const res = await fetch("/v1/intent-front/sessions/" + sid + "/artifacts/" + version + "/preview", {headers:{"X-Intent-Token":token}});
  if (!res.ok) throw Error("无法打开此版本产物");
  const frame = document.createElement("iframe");
  frame.title = "产物全屏预览";
  frame.setAttribute("sandbox","");
  const content = await res.text();
  if (res.headers.get("Content-Type").startsWith("text/html")) {
    const tmpl = document.createElement("template");
    tmpl.innerHTML = content;
    frame.srcdoc = tmpl.content.querySelector("iframe").srcdoc;
  } else {
    const pre = document.createElement("pre");
    pre.textContent = content;
    frame.srcdoc = pre.outerHTML;
  }
  frame.srcdoc = '<meta http-equiv="Content-Security-Policy" content="default-src &apos;none&apos;; style-src &apos;unsafe-inline&apos;; img-src data:; form-action &apos;none&apos;">' + frame.srcdoc;
  $("main").replaceChildren(frame);
}

export function setupSidecar({request, connect, session, notify, input, log, token, signal}) {
  const states = new Map(), pool = new Map();
  let released = "", ticket = 0, foreground = "", desired = "", manual = false, aligning = false;
  const safe = action => async () => { try { await action(); } catch (e) { notify(e.message); } };
  function local(id) {
    if (!states.has(id)) states.set(id, {draftText:"", tab:"chat", scrollTop:0, unread:false, seq:0, sending:0});
    return states.get(id);
  }
  const current = () => pool.get(session());
  const endpoint = r => "/host/sessions/" + encodeURIComponent(r.binding_key);
  const locked = () => manual || (document.body.dataset.mode !== "capsule" &&
      released !== session() && Boolean(input.value || aligning || local(session()).sending || current()?.lrv_busy));
  function paint() {
    const selected = current();
    $("#project-name").textContent = selected?.session_title || selected?.project_name || "等待宿主会话";
    $("#project-name").title = selected?.workspace_path || "";
    $("#pin").textContent = locked() ? "已锁定当前任务" : "自动跟随";
    $("#pin").setAttribute("aria-pressed", String(locked()));
    function priority(r) {
      return [r === selected, r.session_id === foreground,
        r.lrv_busy || ["running","waiting_decision"].includes(r.backend_status),
        r.has_messages, r.host_app !== "unknown", r.last_active_at];
    }
    const rows = [...pool.values()].sort((a,b) => {
      const left = priority(a), right = priority(b);
      for (let i=0; i<left.length; i++) if (left[i] !== right[i]) return right[i] - left[i];
      return 0;
    });
    function label(ref) {
      const status = local(ref.session_id).unread ? "有新回复" : ref.lrv_busy ? "思考中" :
          ({running:"执行中",waiting_decision:"等待决定"})[ref.backend_status];
      return [ref.session_title || ref.project_name, ref.host_app !== "unknown" && ref.host_app, status]
          .filter(Boolean).join(" · ");
    }
    const more = $("#host-more"), rest = rows.slice(3);
    const options = rest.map(ref => [label(ref), ref.session_id]);
    const signature = JSON.stringify(options);
    if (more.dataset.options !== signature) {
      more.replaceChildren(new Option(`更多 (${rest.length})`, ""), ...options.map(([text,id]) => new Option(text,id)));
      more.dataset.options = signature;
      more.hidden = !rest.length;
    }
    more.onchange = safe(() => select(more.value,true));
    $("#host-pills").replaceChildren(...rows.slice(0,3).map(ref => {
      const button = document.createElement("button");
      const state = local(ref.session_id);
      button.textContent = label(ref);
      button.title = [ref.workspace_path,ref.session_title].filter(Boolean).join(" ").trim();
      button.dataset.unread = String(state.unread);
      button.dataset.status = ref.lrv_busy ? "thinking" : ref.backend_status;
      button.setAttribute("aria-pressed",String(ref.session_id === session()));
      button.onclick = safe(() => select(ref.session_id,true));
      return button;
    }));
  }
  async function select(id, explicit=false) {
    if (!id || !pool.has(id) || (!explicit && locked())) return;
    if (explicit) { manual = false; aligning = false; released = session(); }
    if (id === session() && !desired) { local(id).unread=false; paint(); return; }
    if (desired === id && !explicit) return;
    desired = id;
    try { await connect(id, () => desired === id && (explicit || !locked())); }
    finally { if (desired === id) desired = ""; }
  }
  function follow() {
    if (!locked() && foreground) void safe(() => select(foreground))();
  }
  $("#pin").onclick = safe(async () => {
    if (locked()) {
      released = session();
      manual = false;
      aligning = false;
      if (foreground) await select(foreground,true);
    } else { manual = true; released = ""; }
    paint();
  });
  input.addEventListener("input",() => { released = ""; paint(); });
  document.addEventListener("sidecar-mode", () => {
    if (document.body.dataset.mode === "capsule") { manual = aligning = false; follow(); }
    paint();
  });
  function updateRef(r, snapshot=false) {
    const old = pool.get(r.session_id), state = local(r.session_id);
    if ((old || !snapshot) && r.activity_seq > state.seq &&
        (r.session_id !== session() || document.body.dataset.mode === "capsule")) state.unread = true;
    state.seq = Math.max(state.seq,r.activity_seq);
    pool.set(r.session_id,r);
  }
  function apply(event, data) {
    const previous = foreground;
    if (event === "host.sessions") {
      for (const r of data) updateRef(r,true);
      foreground = data.find(r=>r.is_foreground)?.session_id || "";
    } else {
      updateRef(data);
      if (event === "host.focused") foreground = data.session_id;
    }
    paint();
    if (previous !== foreground || event === "host.focused") follow();
  }
  async function listen() {
    while (!signal.aborted) {
      try {
        const res = await fetch("/v1/intent-front/host/events",{headers:{"X-Intent-Token":token()},signal});
        if (!res.ok) throw Error("会话池连接中断");
        const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
        let pending = "";
        while (true) {
          const {value,done} = await reader.read();
          if (done) break;
          const frames = (pending + value).split("\n\n");
          pending = frames.pop();
          for (const frame of frames) {
            const match = /^event: (.+)\ndata: (.+)$/s.exec(frame);
            if (match) apply(match[1],JSON.parse(match[2]));
          }
        }
      } catch { if (signal.aborted) return; }
      await new Promise(resolve => setTimeout(resolve,750));
    }
  }
  async function refreshBrief() {
    const current = ++ticket, sid = session();
    const result = await request("/sessions/" + sid + "/brief/export");
    if (current === ticket && sid === session()) $("#side-brief pre").textContent = result.markdown;
  }
  function tab(name, restoring=false) {
    const state = local(session());
    if (!restoring && document.body.dataset.tab === "chat" && log.clientHeight) {
      state.scrollTop = log.scrollTop;
    }
    document.body.dataset.tab = name;
    if (name === "chat") log.scrollTop = state.scrollTop;
    for (const b of $("#side-tabs").children) b.setAttribute("aria-pressed", String(b.dataset.tab === name));
    if (name === "brief" && session()) void safe(refreshBrief)();
  }
  tab("chat");
  for (const b of $("#side-tabs").children) b.onclick = () => tab(b.dataset.tab);
  $("#new-task").onclick = safe(async () => {
    if (current()) {
      const data = await request(endpoint(current()) + "/spawn","POST",{});
      updateRef(data.binding);
      await select(data.session_id,true);
    } else await connect((await request("/sessions","POST",{})).session_id);
    tab("chat");
  });
  $("#inject").onclick = safe(async () => {
    const sid = session(), ref = current();
    const {markdown} = await request("/sessions/" + sid + "/brief/export");
    if (session() !== sid) return;
    const result = await request("/desktop/inject","POST",{text:markdown,session_id:sid,binding_key:ref?.binding_key});
    async function detach() {
      if (ref) await request(endpoint(ref) + "/detach","POST",{});
      if (session() === sid) { released = sid; manual = aligning = false; paint(); follow(); }
    }
    if (result.mode === "pasted") { await detach(); return; }
    try {
      await navigator.clipboard.writeText(markdown);
      await detach();
      notify((result.reason ? result.reason + "。 " : "") + "已复制结构化简报，切回软件 Ctrl+V 即可");
    } catch {
      const dialog = $("#manual-copy");
      dialog.querySelector("textarea").value = markdown;
      dialog.showModal();
      dialog.querySelector("textarea").select();
    }
  });
  return {
    tab,
    recoverDraft(id,text) { if (!local(id).draftText) local(id).draftText = text; },
    save(id) {
      const state = local(id);
      state.draftText = input.value;
      state.tab = document.body.dataset.tab;
      if (state.tab === "chat" && log.clientHeight) state.scrollTop = log.scrollTop;
    },
    load(id) {
      const state = local(id);
      input.value = state.draftText;
      tab(state.tab,true);
      state.unread = false;
      aligning = false;
      paint();
    },
    sending(id, delta) {
      local(id).sending += delta;
      if (delta > 0) { released = ""; aligning = true; }
      paint();
    },
    async restore() {
      const rows = await request("/host/sessions");
      for (const r of rows) updateRef(r,true);
      foreground = rows.find(r=>r.is_foreground)?.session_id || "";
      if (rows.length) await select(foreground || rows[0].session_id,true);
      paint();
      return rows.length > 0;
    },
    listen,
    update(front, back, busy, run, version) {
      const line = $("#compact-status");
      line.textContent = "前端 " + $("#front-model").textContent + " · " + front + " → 后端 " + $("#back-model").textContent + " · " + back;
      line.title = line.textContent;
      $("#capsule span").textContent = busy ? "对齐中" : run?.status === "running" ? "后端执行中" : run?.status === "waiting_decision" ? "等待决定" : "待命";
      $('[data-tab="ledger"] small').textContent = $("#ledger").querySelectorAll("li").length;
      $('[data-tab="brief"] small').textContent = "v" + version;
      if (document.body.dataset.tab === "brief") void safe(refreshBrief)();
    }
  };
}
