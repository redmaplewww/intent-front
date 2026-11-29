import {compact, previewMode, renderPreview, openPreview, setupSidecar} from "./sidecar.js";
const API = "/v1/intent-front";
const savedSession = "intent-front.session";
const $ = (selector) => document.querySelector(selector);
async function mount({ signal, notify }) {
  const url = (path2) => API + path2;
  const make = (tag, text = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  };
  const error = (err) => {
    if (!signal.aborted) notify(String(err), "bad");
  };
  const button = (label, act) => {
    const node = make("button", label);
    node.type = "button";
    node.onclick = () => void act().catch(error);
    return node;
  };
  const details = (label, ...nodes) => {
    const d = make("details");
    d.append(make("summary", label), ...nodes);
    return d;
  };
  async function request(path2, method = "GET", body) {
    const res = await fetch(url(path2), { method, signal, headers: {
      "X-Intent-Token": accessToken,
      ...(path2 === "/desktop/inject" && window.pywebview?.token ? {"X-Sidecar-Window":window.pywebview.token} : {}),
      "Content-Type": "application/json"
    }, body: body === void 0 ? void 0 : JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求失败 HTTP " + res.status);
    return data;
  }
  const log = $("#chat-log"), composer = $("#composer");
  const input = make("textarea"), status = make("output");
  input.setAttribute("aria-label", "输入消息");
  input.placeholder = "说说你的需求，也可以随时补充或改口";
  input.rows = 3;
  const send = make("button", "发送");
  send.type = "submit";
  log.className = "intent-log";
  log.setAttribute("role", "log");
  composer.append(input, send, status);
  const sending = make("output");
  composer.append(make("small", "Enter 发送 · Shift+Enter 换行"), sending);
  let submittedEnter = false;
  input.onkeydown = (e) => {
    submittedEnter = false;
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      submittedEnter = true;
      composer.requestSubmit();
    }
  };
  const lineBreak = (e) => e.inputType === "insertLineBreak" || e.inputType === "insertParagraph" || e.inputType === "insertText" && e.data === "\n";
  input.addEventListener("beforeinput", (e) => {
    if (submittedEnter && !e.isComposing && lineBreak(e) && e.cancelable) e.preventDefault();
  });
  input.addEventListener("input", (event) => {
    const e = event;
    if (submittedEnter && !e.isComposing && lineBreak(e) && input.value === "\n") input.value = "";
    submittedEnter = false;
  });
  input.onblur = input.onpointerdown = () => {
    submittedEnter = false;
  };
  const ledger = $("#ledger"), proposal = $("#proposal"), scopeBody = $("#scope-details");
  const preview = $("#preview"), runs = $("#runs"), briefPanel = $("#brief");
  $("#open-rules").onclick = () => $("#rules").showModal();
  $("#bridge").onclick = () => {
    briefPanel.open = true;
    briefPanel.querySelector("summary").focus();
    briefPanel.scrollIntoView({block: "center"});
  };
  $("#enlarged").onclose = () => $("#large-frame").replaceChildren();
  const sessions = make("select");
  sessions.setAttribute("aria-label", "历史会话");
  sessions.onchange = () => void connect(sessions.value).catch(error);
  let sid = "", stream = null, epoch = 0;
  const path = () => "/sessions/" + sid;
  const options = make("select");
  options.setAttribute("aria-label", "新会话的工作范围");
  async function scopes() {
    const list = await request("/scopes");
    options.replaceChildren(new Option("无档案 · 直接开始", ""));
    for (const s of list) options.add(new Option(s.domain, s.scope_id));
  }
  const title = make("input"), material = make("textarea"), scopeId = make("input");
  for (const [el, label] of [[title, "资料标题"], [material, "已脱敏的资料原文"], [scopeId, "工作范围标识"]]) {
    el.placeholder = label;
    el.setAttribute("aria-label", label);
  }
  const candidate = make("pre"), confirm = button("确认保存工作范围", async () => {
    if (!draft) return;
    await request("/scopes/" + draft.scope_id, "PUT", draft);
    await scopes();
    options.value = draft.scope_id;
    draft = null;
    candidate.textContent = "";
    confirm.hidden = true;
    notify("已保存，可用此档案新建会话");
  });
  let draft = null;
  confirm.hidden = true;
  const create = button("新建会话", async () => {
    await ready;
    await connect((await request("/sessions", "POST", { scope_id: options.value || null })).session_id);
  });
  $("#session-tools").prepend(sessions, create);
  $("#scope-choice").append(options);
  const materials = make("section");
  materials.append(make("h3", "挂载会话资料"));
  const file = make("input");
  file.type = "file";
  file.accept = ".txt,.md,.json";
  file.setAttribute("aria-label", "选择本地文本文件");
  file.onchange = async () => {
    const selected = file.files?.[0];
    if (!selected) return;
    try {
      const text = await selected.text();
      if (file.files?.[0] === selected) {
        title.value = selected.name;
        material.value = text;
      }
    } catch (err) {
      error(err);
    }
  };
  materials.append(file);
  materials.append(title, material, button("挂载到当前会话", async () => {
    await ready;
    await request(path() + "/docs", "POST", { title: title.value, text: material.value });
    notify("资料已挂载");
  }));
  const extraction = details("工作范围草案提取", scopeId, button("从资料提取工作范围草案", async () => {
    draft = await request("/scopes/draft", "POST", { scope_id: scopeId.value, title: title.value, text: material.value });
    candidate.textContent = JSON.stringify(draft, null, 2);
    confirm.hidden = false;
  }), candidate, confirm);
  $("#rules").append(materials, extraction);
  let selectedVersion = "", latestSnapshot;
  const sidecar = compact ? setupSidecar({request, connect, session: () => sid, notify, input, log, token: () => accessToken, signal}) : null;
  function fill(text) {
    sidecar?.tab("chat");
    input.value = text;
    input.focus();
  }
  function render(s) {
    latestSnapshot = s;
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
    log.replaceChildren(...s.messages.map((m) => {
      const row = make("article");
      row.dataset.role = m.role;
      row.append(make("strong", m.role === "user" ? "你" : m.role === "assistant" ? "意图助手" : "后端提问"), make("p", m.text));
      if (m.status === "failed") row.append(make("p", m.error), button("重试", async () => {
        await request(path() + "/retry/" + m.msg_id, "POST");
      }));
      return row;
    }));
    if (!s.messages.length) {
      const guide = make("section");
      guide.className = "guide";
      guide.append(make("h3", "从一句需求开始"));
      const steps = make("ol");
      for (const step of ["聊需求，或挂载业务规则", "在意图账本核对约束与红线", "确认后异步派工，在产物区预览成品"]) steps.append(make("li", step));
      guide.append(steps);
      for (const [label, sample] of [
        ["先聊聊（不派工）", "先聊聊，别动手。我想让值班交接单更清晰"],
        ["防踩红线", "帮我设计一个审批处置台，先对齐哪些高风险项必须锁死、不能一键放行"],
        ["直接出单页草稿", "帮我起草一份可复制的值班交接单 HTML 页面，直接出稿"]
      ]) guide.append(button(label, async () => fill(sample)));
      log.append(guide);
    }
    if (atBottom && s.messages.length) log.scrollTop = log.scrollHeight;
    const trigger = s.messages.filter(m => m.role !== "assistant").at(-1);
    const busy = trigger?.status === "received";
    const stage = busy && s.events.slice().reverse().find(e => e.kind === "lrv.status" && e.data.msg_id === trigger.msg_id);
    const frontState = busy ? (stage?.data.stage === "v_case_check" ? "正在核对红线 V…" : "正在理解 L…")
      : trigger?.status === "replied" ? "已对齐" : trigger?.status === "failed" ? "理解失败" : "待命";
    setStage("#front-node", frontState, busy ? "active" : trigger?.status === "failed" ? "failed" : "");
    status.textContent = busy ? frontState : "";
    const names = s.docs.filter(d => d.doc_id.startsWith("rule-") && d.doc_id !== "rule-truncation").map(d => d.title);
    const scopeName = $("#scope-name");
    scopeName.title = names.join("、");
    scopeName.textContent = s.scope ? "规则档案：" + [s.scope.domain,s.scope.role].filter(Boolean).join(" · ") :
        names.length ? `已自动加载 ${names.length} 份项目规则（${names.slice(0,2).join("、")}${names.length > 2 ? " 等" : ""}）` :
        "规则档案：尚未关联（自由对话模式）";
    scopeBody.replaceChildren(make("p", s.scope ? s.scope.domain + " · " + s.scope.role : "尚未关联工作范围"));
    if (s.scope) {
      const sc = s.scope;
      const rules = [
        ...sc.entities.map((e) => e.name + " · " + e.rule),
        ...sc.handoff ? [sc.handoff.downstream + " · " + sc.handoff.requirement] : [],
        ...sc.local_exceptions,
        ...sc.golden_cases.map((c) => c.summary + " → " + c.expected),
        ...sc.out_of_scope
      ];
      scopeBody.append(details("查看档案", ...rules.map((text) => make("p", text))));
    }
    const l = s.ledger;
    ledger.replaceChildren();
    function clause(group, text, tone) {
      const item = make("li", text);
      item.dataset.tone = tone;
      item.append(button("纠正", async () => fill("纠正「" + text + "」：")));
      group.append(item);
    }
    for (const [name, tone, values] of [
      ["当前目标 Goal", "goal", l.goal ? [l.goal] : []],
      ["已确认约束", "confirmed", l.confirmed.map(c => c.text)],
      ["业务硬前提 / 红线", "rule", l.domain_rules.map(r => r.rule)],
      ["已否决做法", "rejected", l.rejected.map(r => r.belief + " · 否决原因：" + r.reason)],
      ["暂定假设 / 待确认缺口", "pending", [...l.assumptions.map(a => a.text), ...l.open_gaps]]
    ]) {
      if (!values.length) continue;
      const label = make("strong", name), list = make("ul");
      label.className = "tag " + tone;
      for (const raw of values) clause(list, raw.replace(/[(（]msg\s+[0-9a-f-]+[)）]/gi, "").trim(), tone);
      ledger.append(label, list);
    }
    if (!ledger.childElementCount) ledger.append(make("p", "开始对话后，这里会实时沉淀你的目标、已确认约束、业务红线和已否决做法。"));
    const brief = s.briefs.at(-1), pendingDispatch = s.pending_dispatch, body = $("#brief-body");
    const displayBrief = brief || pendingDispatch?.brief;
    $("#dispatch-state").textContent = pendingDispatch ? "待确认派工 v" + pendingDispatch.brief.intent_version : brief ? "已派发 v" + brief.intent_version : "尚未派工";
    body.replaceChildren();
    if (displayBrief) {
      const fields = make("dl");
      for (const [key, label] of [["goal","目标"], ["must_keep","必须保留"], ["do_not","严禁事项"], ["delta_from_prev","变更说明"], ["done_when","验收条件"]]) {
        const value = displayBrief[key];
        fields.append(make("dt", label), make("dd", (Array.isArray(value) ? value.join("\n") : value) || "无"));
      }
      body.append(make("strong", "v" + displayBrief.intent_version + " · " + displayBrief.mode + (pendingDispatch && !brief ? "（待确认）" : "")), fields);
    } else body.append(make("p", "尚未向后端派发简报（当前处于纯对齐阶段）"));
    proposal.replaceChildren();
    if (pendingDispatch) {
      const gate = make("div");
      gate.className = "dispatch-gate";
      gate.append(
        make("strong", `待确认派工：v${pendingDispatch.brief.intent_version} · ${pendingDispatch.mode === "execute" ? "正式执行" : "试样草稿"}`),
        make("p", pendingDispatch.brief.goal),
        button("确认派工执行", async () => {
          await request(path() + "/dispatch/confirm", "POST", { dispatch_id: pendingDispatch.dispatch_id });
          notify("已确认并派发给后端执行");
        }),
        button("暂不派工，继续对齐", async () => {
          await request(path() + "/dispatch/cancel", "POST", { dispatch_id: pendingDispatch.dispatch_id });
          notify("已取消本次派工，继续对齐意图");
        })
      );
      proposal.append(gate);
    }
    const prop = s.scope_proposal;
    if (prop) proposal.append(
      make("p", prop.summary),
      make("pre", JSON.stringify(prop.patch, null, 2)),
      button("确认更新长期工作范围", async () => {
        await request(path() + "/scope-proposal/confirm", "POST", { proposal_id: prop.proposal_id });
      })
    );
    runs.replaceChildren();
    const states = { running: "执行中", waiting_decision: "等待决定", failed: "失败", interrupted: "已停止", completed: "已完成" };
    const run = s.runs.at(-1);
    const backState = run ? ({completed: "已交付 v" + run.intent_version, failed: "执行失败", running: "v" + run.intent_version + " 执行中"})[run.status] || states[run.status] : "待命";
    setStage("#back-node", backState, run?.status === "running" ? "active" : run?.status || "");
    sidecar?.update(frontState, backState, busy, run, brief?.intent_version || 0);
    const visibleRuns = s.runs.filter((r, i) => i === s.runs.length - 1 || ["running", "waiting_decision"].includes(r.status));
    for (const r of visibleRuns) {
      const row = make("p", "v" + r.intent_version + " · " + states[r.status] + " ");
      row.className = "run " + r.status;
      if (["running", "waiting_decision"].includes(r.status)) row.append(button("暂停 / 停止后端", async () => {
        await request(path() + "/stop", "POST", { run_id: r.run_id });
      }));
      if (r.status === "failed") {
        const failure = s.events.slice().reverse().find((e) => e.kind === "backend.progress" && e.data.run_id === r.run_id && e.data.status === "failed");
        row.append(make("span", failure?.data.summary || "后端运行失败，未记录详细原因。"));
        if (r === s.runs.at(-1)) row.append(button("重试后端", async () => {
          await request(path() + "/runs/" + r.run_id + "/retry", "POST");
        }));
      }
      runs.append(row);
    }
    const progress = s.progress;
    if (progress) runs.append(make("p", progress));
    const versions = [s.current_artifact, ...s.historical_artifacts.slice().reverse()].filter((a) => !!a);
    const artifact = selectedVersion ? versions.find((a) => String(a.intent_version) === selectedVersion) : s.current_artifact;
    preview.replaceChildren(make("p", artifact ? "v" + artifact.intent_version + " · " + artifact.summary : s.runs.at(-1)?.status === "failed" ? "本次运行未交付产物" : "等待后端产物"));
    const version = make("select");
    version.setAttribute("aria-label", "产物版本");
    version.add(new Option("当前版", ""));
    for (const a of s.historical_artifacts.slice().reverse())
      version.add(new Option("历史版 v" + a.intent_version, String(a.intent_version)));
    version.value = selectedVersion;
    version.onchange = () => {
      selectedVersion = version.value;
      render(latestSnapshot);
    };
    const toolbar = make("div");
    toolbar.className = "toolbar";
    toolbar.append(version);
    preview.prepend(toolbar);
    if (!selectedVersion && s.artifact_notice) preview.append(make("strong", s.artifact_notice));
    if (artifact) toolbar.append(button("一键复制", async () => {
      await navigator.clipboard.writeText(artifact.artifact_content || artifact.artifact_ref || artifact.summary);
      notify("已复制");
    }));
    if (artifact && compact) toolbar.append(button("在浏览器打开", () => openPreview(sid, artifact.intent_version)));
    if (artifact?.artifact_content && !compact) {
      const content = artifact.artifact_content;
      if (/^\s*(?:<!doctype html|<html[\s>])/i.test(content)) {
        const frame = make("iframe");
        frame.title = "产物预览 v" + artifact.intent_version;
        frame.setAttribute("sandbox", "");
        const template = make("template");
        template.innerHTML = content;
        template.content.querySelectorAll("meta,base,script,iframe,object,embed,link,form").forEach((el) => el.remove());
        template.content.querySelectorAll("[href]").forEach((el) => el.removeAttribute("href"));
        frame.srcdoc = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">` + template.innerHTML;
        toolbar.append(button("全屏预览", async () => {
          $("#preview-heading").textContent = frame.title;
          $("#large-frame").replaceChildren(frame.cloneNode());
          $("#enlarged").showModal();
        }));
        preview.append(frame);
      } else {
        preview.append(make("pre", content));
      }
    }
    if (artifact?.artifact_ref) preview.append(make("small", artifact.artifact_ref));

  }
  async function connect(id, allowed = () => true) {
    const generation = ++epoch;
    const local = new AbortController();
    const sessionPath = "/sessions/" + id;
    const initial = await request(sessionPath);
    if (generation !== epoch || signal.aborted) return;
    const list = compact ? [] : await request("/sessions");
    if (generation !== epoch || signal.aborted) return;
    if (!allowed()) return;
    stream?.abort();
    stream = local;
    if (sid && sid !== id) sidecar?.save(sid);
    sessions.replaceChildren(...list.map((s, i) => new Option(s.title === "新会话" ? "新会话 " + (list.length - i) : s.title, s.session_id)));
    sessions.value = id;
    selectedVersion = "";
    if (sid && sid !== id) {
      input.value = title.value = material.value = scopeId.value = candidate.textContent = "";
      draft = null;
      confirm.hidden = true;
      const file = materials.querySelector("input[type=file]");
      if (file) file.value = "";
    }
    sid = id;
    sessionStorage.setItem(savedSession, sid);
    render(initial);
    sidecar?.load(id);
    refreshSending();
    let cursor = initial.events.at(-1)?.seq || 0;
    async function listen() {
      while (!local.signal.aborted && !signal.aborted) {
        try {
          const res = await fetch(url(sessionPath + "/events?after=" + cursor), {
            headers: { "X-Intent-Token": accessToken },
            signal: local.signal
          });
          if (!res.ok || !res.body) throw new Error("事件流中断");
          const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
          let buffer = "";
          while (!local.signal.aborted) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += value;
            const frames = buffer.split("\n\n");
            buffer = frames.pop();
            if (frames.some((frame) => frame.startsWith("id: ") && Number(frame.split("\n", 1)[0].slice(4)) > cursor)) {
              const snapshot = await request(sessionPath);
              if (stream !== local || signal.aborted) return;
              render(snapshot);
              cursor = snapshot.events.at(-1)?.seq || cursor;
            }
          }
        } catch {
          if (local.signal.aborted || signal.aborted) return;
          status.textContent = "正在恢复事件连接…";
        }
        if (!local.signal.aborted) await new Promise((resolve) => setTimeout(resolve, 650));
      }
    }
    void listen();
  }
  signal.addEventListener("abort", () => stream?.abort(), { once: true });
  const ready = (async () => {
    await scopes();
    if (sidecar && await sidecar.restore()) return;
    const previous = sessionStorage.getItem(savedSession);
    if (previous) {
      try {
        await connect(previous);
        return;
      } catch {
        if (signal.aborted) return;
      }
    }
    await connect((await request("/sessions", "POST", {})).session_id);
  })();
  void ready.then(() => sidecar?.listen()).catch(error);
  const receipts = new Map();
  const pendingBySession = new Map();
  function refreshSending() {
    sending.textContent = pendingBySession.get(sid) ? "正在发送…" : "";
  }
  composer.onsubmit = async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    let target = sid;
    const failedReceipt = receipts.get(target);
    const clientId = failedReceipt?.text === text ? failedReceipt.id : crypto.randomUUID();
    receipts.delete(target);
    const origin = target;
    sidecar?.sending(origin,1);
    pendingBySession.set(origin,(pendingBySession.get(origin) || 0) + 1);
    refreshSending();
    input.focus();
    try {
      await ready;
      target ||= sid;
      await request("/sessions/" + target + "/messages", "POST", { client_msg_id: clientId, text });
    } catch (err) {
      receipts.set(target,{text,id:clientId});
      if (target !== sid) sidecar?.recoverDraft(target,text);
      if (!input.value && target === sid) {
        input.value = text;
      }
      error(err);
    } finally {
      sidecar?.sending(origin,-1);
      pendingBySession.set(origin,pendingBySession.get(origin)-1);
      refreshSending();
    }
  };
}

let accessToken = '';
const panel = document.querySelector('#settings');
const notice = document.querySelector('#notice');
const form = document.querySelector('#settings-form');
const status = document.querySelector('#settings-status');

const login = document.querySelector('#login');
let config;
let noticeTimer;
function notify(text) {
  clearTimeout(noticeTimer);
  notice.textContent = text;
  if (text) noticeTimer = setTimeout(() => { notice.textContent = ""; }, 4500);
}

async function settingsRequest(path = '', method = 'GET', body) {
  const response = await fetch(API + '/settings' + path, {
    method, headers: {'Content-Type': 'application/json', 'X-Intent-Token': accessToken},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (response.status === 401) {
    if (document.body.dataset.mode === "capsule") {
      login.dataset.pending = "true";
    } else if (!login.open) login.showModal();
    throw Error('请输入访问令牌');
  }
  const data = await response.json();
  if (!response.ok) throw Error(data.detail || '配置请求失败');
  return data;
}
function showFields() {
  const adapter = form.elements.backend_adapter.value;
  const provider = form.elements.llm_provider.value;
  for (const label of form.querySelectorAll('[data-adapters]')) {
    label.hidden = !label.dataset.adapters.split(' ').includes(adapter);
  }
  for (const label of form.querySelectorAll('[data-providers]')) {
    label.hidden = !label.dataset.providers.split(' ').includes(provider);
  }
}
function setStage(selector, text, state) {
  const node = $(selector);
  node.dataset.state = state;
  node.querySelector("output").textContent = text;
}
function display(value) {
  config = value;
  $("#front-model").textContent = value.llm_provider === "demo" ? "demo" : value.llm_model;
  $("#back-model").textContent = value.backend_adapter;
}
function populate() {
  for (const input of form.elements) {
    if (!(input.name in config)) continue;
    if (input.type === 'checkbox') { input.checked = config[input.name]; continue; }
    if (input.name === 'project_roots') { input.value = config.project_roots.join('\n'); continue; }
    input.value = input.name === 'backend_command' ? JSON.stringify(config[input.name]) : config[input.name];
  }
  for (const [key, flag] of [['llm_api_key','has_api_key'],['backend_api_key','backend_has_api_key'],['backend_token','backend_has_token']]) {
    form.elements[key].value = '';
    form.elements[key].placeholder = config[flag] ? '已配置，留空保留' : '可选';
  }
  status.textContent = '';
  showFields();
}
document.querySelector('#config-button').onclick = async () => {
  try {
    if (!config) return;
    populate();
    panel.showModal();
  } catch (e) { notify(e.message); }
};
form.onchange = showFields;
const settingsButtons = [...form.querySelectorAll('button')];
async function applySettings(action) {
  if (form.getAttribute('aria-busy') === 'true') return;
  form.setAttribute('aria-busy','true');
  for (const button of settingsButtons) button.disabled = true;
  try {
    const values = Object.fromEntries(new FormData(form));
    values.backend_reuse_host_session = form.elements.backend_reuse_host_session.checked;
    values.project_roots = values.project_roots.split(/\r?\n/).map(path=>path.trim()).filter(Boolean);
    values.backend_command = JSON.parse(values.backend_command || '[]');
    display(await settingsRequest('', 'PUT', values));
    populate();
    if (action === 'save') { panel.close(); notify('配置已应用'); return; }
    status.textContent = '正在检测…';
    status.textContent = (await settingsRequest('/test-' + action, 'POST')).detail;
  } catch (e) { status.textContent = e.message; }
  finally {
    form.removeAttribute('aria-busy');
    for (const button of settingsButtons) button.disabled = false;
  }
}
for (const button of settingsButtons.filter(b => b.type === 'button')) {
  button.onclick = () => applySettings(button.value);
}
form.onsubmit = event => { event.preventDefault(); void applySettings('save'); };
document.querySelector('#close-settings').onclick = () => panel.close();
let mounted = false;
async function start() {
  try {
    display(await settingsRequest());
    if (previewMode) return await renderPreview(accessToken);
    if (!mounted) {
      mounted = true;
      await mount({root:document.querySelector('main'), signal:new AbortController().signal, notify});
    }
    notify('');
  } catch (e) { notify(e.message); }
}
document.querySelector('#login-form').onsubmit = event => {
  event.preventDefault();
  accessToken = document.querySelector('#token').value;
  document.querySelector('#token').value = '';
  login.close();
  void start();
};
void start();
