const API = "/v1/intent-front";
const savedSession = "intent-front.session";
async function mount({ root, signal, notify }) {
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
      "Content-Type": "application/json"
    }, body: body === void 0 ? void 0 : JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求失败 HTTP " + res.status);
    return data;
  }
  const layout = make("div");
  layout.className = "intent-layout";
  const chat = make("section"), right = make("div"), log = make("div"), composer = make("form");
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
  chat.append(make("h2", "对话"), log, composer);
  const scopeBody = make("div"), ledger = make("div"), proposal = make("div");
  const profileBody = make("div");
  profileBody.className = "intent-profile-body";
  profileBody.append(scopeBody, ledger, proposal);
  const profileCard = details("工作范围与当前意图", profileBody);
  profileCard.open = true;
  const artifacts = make("section"), preview = make("div"), runs = make("div"), history = make("div");
  artifacts.append(make("h2", "后端产物"), runs, preview, history);
  right.append(profileCard, artifacts);
  layout.append(chat, right);
  const bar = make("header");
  bar.className = "intent-bar";
  bar.append(make("h1", "意图协作"));
  root.append(bar, layout);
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
  bar.append(sessions, create, document.querySelector("#config-button"), document.querySelector("#active-config"));
  const materials = details("资料挂载", options);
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
  artifacts.before(materials, extraction);
  let selectedVersion = "", latestSnapshot;
  function fill(text) {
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
      log.append(make("p", "可以先讨论需求，也可以直接交代要做的事。"));
      for (const sample of ["先聊聊，别动手。我想让值班交接单更清晰", "帮我起草一份可复制的交接清单"]) {
        log.append(button(sample, async () => fill(sample)));
      }
    }
    if (atBottom) log.scrollTop = log.scrollHeight;
    const latest = s.events.at(-1);
    status.textContent = latest?.kind === "lrv.status" ? latest.data.stage === "v_case_check" ? "正在核对案例…" : "正在理解…" : "";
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
    ledger.replaceChildren(make("h3", l.goal || "当前意图"));
    const columns = [
      ["已确认", l.confirmed.map((c) => c.text)],
      ["暂定假设", l.assumptions.map((a) => a.text)],
      ["业务硬前提", l.domain_rules.map((r) => r.rule)],
      ["已否决", l.rejected.map((r) => r.belief + " · " + r.reason)],
      ["待确认", l.open_gaps]
    ];
    for (const [name, rows] of columns) if (rows.length) {
      const ul = make("ul");
      for (const raw of rows) {
        const text = raw.replace(/[(（]msg\s+[0-9a-f-]+[)）]/gi, "").trim();
        const item = make("li", text);
        if (["已确认", "暂定假设"].includes(name)) {
          item.append(button("纠正", async () => fill("纠正「" + text + "」：")));
        }
        ul.append(item);
      }
      ledger.append(make("strong", name), ul);
    }
    proposal.replaceChildren();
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
    const visibleRuns = s.runs.filter((r, i) => i === s.runs.length - 1 || ["running", "waiting_decision"].includes(r.status));
    for (const r of visibleRuns) {
      const row = make("p", "v" + r.intent_version + " · " + states[r.status] + " ");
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
    preview.prepend(version);
    if (!selectedVersion && s.artifact_notice) preview.append(make("strong", s.artifact_notice));
    if (artifact) preview.append(button("一键复制", async () => {
      await navigator.clipboard.writeText(artifact.artifact_content || artifact.artifact_ref || artifact.summary);
      notify("已复制");
    }));
    if (artifact?.artifact_content) {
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
        preview.append(frame);
      } else {
        preview.append(make("pre", content));
      }
    }
    if (artifact?.artifact_ref) preview.append(make("small", artifact.artifact_ref));
    history.replaceChildren();
  }
  async function connect(id) {
    const generation = ++epoch;
    stream?.abort();
    const local = new AbortController();
    stream = local;
    const sessionPath = "/sessions/" + id;
    const initial = await request(sessionPath);
    if (generation !== epoch || signal.aborted) return;
    const list = await request("/sessions");
    if (generation !== epoch || signal.aborted) return;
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
              if (generation !== epoch || signal.aborted) return;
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
  void ready.catch(error);
  let failedReceipt = null;
  let pending = 0;
  composer.onsubmit = async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    let target = sid;
    const clientId = failedReceipt?.session === target && failedReceipt.text === text ? failedReceipt.id : crypto.randomUUID();
    failedReceipt = null;
    pending++;
    sending.textContent = "正在发送…";
    input.focus();
    try {
      await ready;
      target ||= sid;
      await request("/sessions/" + target + "/messages", "POST", { client_msg_id: clientId, text });
    } catch (err) {
      if (!input.value && target === sid) {
        input.value = text;
        failedReceipt = { session: target, text, id: clientId };
      }
      error(err);
    } finally {
      if (--pending === 0) sending.textContent = "";
    }
  };
}

let accessToken = '';
const panel = document.querySelector('#settings');
const notice = document.querySelector('#notice');
const form = document.querySelector('#settings-form');
const status = document.querySelector('#settings-status');
const badge = document.querySelector('#active-config');
const login = document.querySelector('#login');
let config;
function notify(text) { notice.textContent = text; }

async function settingsRequest(path = '', method = 'GET', body) {
  const response = await fetch(API + '/settings' + path, {
    method, headers: {'Content-Type': 'application/json', 'X-Intent-Token': accessToken},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (response.status === 401) {
    login.showModal();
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
function display(value) {
  config = value;
  badge.textContent = (value.llm_provider === 'demo' ? '本地演示' : value.llm_model) + ' · ' + value.backend_adapter;
}
function populate() {
  for (const input of form.elements) {
    if (!(input.name in config)) continue;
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
    display(await settingsRequest());
    populate();
    panel.showModal();
  } catch (e) { notify(e.message); }
};
form.onchange = showFields;
form.onsubmit = async event => {
  event.preventDefault();
  const action = event.submitter?.value;
  try {
    const values = Object.fromEntries(new FormData(form));
    values.backend_command = JSON.parse(values.backend_command || '[]');
    display(await settingsRequest('', 'PUT', values));
    populate();
    if (action === 'save') { panel.close(); notify('配置已应用'); return; }
    status.textContent = '正在检测…';
    status.textContent = (await settingsRequest('/test-' + action, 'POST')).detail;
  } catch (e) { status.textContent = e.message; }
};
document.querySelector('#close-settings').onclick = () => panel.close();
let mounted = false;
async function start() {
  try {
    display(await settingsRequest());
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
setInterval(async () => {
  if (mounted && !document.hidden && !panel.open && !login.open) {
    try { display(await settingsRequest()); } catch (e) { notify(e.message); }
  }
}, 15000);
