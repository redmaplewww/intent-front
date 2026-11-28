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

export function setupSidecar({request, connect, session, notify}) {
  let project, ticket = 0;
  const safe = action => async () => { try { await action(); } catch (e) { notify(e.message); } };
  async function bind(folder, fresh=false) {
    const result = await request("/workspaces/bind","POST",{path:folder,new_session:fresh});
    await connect(result.session_id);
    project = result.workspace;
    $("#project-name").textContent = project.name;
    $("#project-name").title = project.path;
    tab("chat");
  }
  async function refreshBrief() {
    const current = ++ticket, sid = session();
    const result = await request("/sessions/" + sid + "/brief/export");
    if (current === ticket && sid === session()) $("#side-brief pre").textContent = result.markdown;
  }
  function tab(name) {
    document.body.dataset.tab = name;
    for (const b of $("#side-tabs").children) b.setAttribute("aria-pressed", String(b.dataset.tab === name));
    if (name === "brief" && session()) void safe(refreshBrief)();
  }
  tab("chat");
  for (const b of $("#side-tabs").children) b.onclick = () => tab(b.dataset.tab);
  $("#new-task").onclick = safe(async () => {
    if (project) await bind(project.path,true);
    else await connect((await request("/sessions","POST",{})).session_id);
    tab("chat");
  });
  $("#bind-project").onclick = safe(async () => {
    if (!native()) { $("#bind-dialog").showModal(); return; }
    const folder = await native().pick_folder();
    if (folder) await bind(folder);
  });
  $("#bind-dialog").onclose = safe(async () => {
    const dialog = $("#bind-dialog"), value = dialog.returnValue;
    dialog.returnValue = "";
    if (value === "bind") await bind(dialog.querySelector("input").value);
  });
  $("#inject").onclick = safe(async () => {
    const sid = session();
    const {markdown} = await request("/sessions/" + sid + "/brief/export");
    if (session() !== sid) return;
    const result = await request("/desktop/inject","POST",{text:markdown});
    if (result.mode === "pasted") return;
    try {
      await navigator.clipboard.writeText(markdown);
      notify("已复制结构化简报，切回软件 Ctrl+V 即可");
    } catch {
      const dialog = $("#manual-copy");
      dialog.querySelector("textarea").value = markdown;
      dialog.showModal();
      dialog.querySelector("textarea").select();
    }
  });
  return {
    tab,
    async restore() {
      const list = await request("/workspaces");
      if (!list.length) return false;
      try { await bind(list[0].path); return true; }
      catch (err) { notify(err.message); return false; }
    },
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
