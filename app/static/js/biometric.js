(() => {
  "use strict";
  const settings = document.querySelector("#biometric");
  const login = document.querySelector("[data-bio-login]");
  const unlock = document.querySelector("[data-bio-unlock]");
  const hint = document.querySelector("[data-bio-hint]");
  if (!settings && !login && !unlock && !hint) return;
  const english = document.documentElement.lang.startsWith("en");
  const t = (zh, en) => english ? en : zh;
  const methods = {
    fingerprint: t("指纹", "Fingerprint"), face: t("人脸", "Face"),
  };
  const errors = {
    failed: t("验证未通过，请重试或使用原有方式。", "Verification failed. Retry or use your usual method."),
    locked: t("识别暂时锁定，请使用原有方式。", "Temporarily locked. Use your usual method."),
    expired: t("本机凭据已失效，请到「我的账号」关闭后重新开启。", "Key expired. Turn this method off and on again in My account."),
    missing: t("请先在系统设置中录入。", "Enroll in system settings first."),
    unsupported: t("本机不支持此方式。", "Unavailable on this device."),
    busy: t("正在验证，请稍后再试。", "Verification in progress. Try again shortly."),
    network: t("无法确认操作结果，请联网后重新加载。", "Unable to confirm. Reconnect and reload."),
    400: t("页面已过期，请重新加载。", "Page expired. Reload to continue."),
    403: t("验证未通过，请检查凭据和权限。", "Check your credentials and permissions."),
    404: t("设备已移除，请重新加载。", "Device removed. Please reload."),
    409: t("授权已变化或过期，请重新加载。", "Authorization changed or expired. Reload to continue."),
    429: t("尝试过于频繁，请稍后重试。", "Too many attempts. Please try later."),
  };
  const element = (tag, cls = "", text = "") => {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    return el;
  };
  const button = (cls, text, action) => {
    const el = element("button", cls, text);
    el.type = "button";
    el.addEventListener("click", action);
    return el;
  };
  const icons = {
    fingerprint: "M2.5 9a10 10 0 0 1 19 0M3 14v-1a9 9 0 0 1 18 0v3M6.5 18c.5-2 .4-4 .5-5a5 5 0 1 1 10 0c0 6 2 6 2 6M9 21c1-2 1-5 1-8a2 2 0 1 1 4 0c0 4 .3 6 2 8M12 20v1",
    face: "M3 8V5q0-2 2-2h3M16 3h3q2 0 2 2v3M21 16v3q0 2-2 2h-3M8 21H5q-2 0-2-2v-3M8 9v2M16 9v2M9 15q3 3 6 0",
    phone: "M7 2h10q2 0 2 2v16q0 2-2 2H7q-2 0-2-2V4q0-2 2-2M11 18h2",
    lock: "M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 15v2",
    parent: "M12 2L4 5v6q0 6 8 11 8-5 8-11V5zM8 12l3 3 5-6",
  };
  function icon(key) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const path = document.createElementNS(svg.namespaceURI, "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    path.setAttribute("d", icons[key]);
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.8");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("fill", "none");
    svg.append(path);
    return svg;
  }

  const view = settings?.dataset.view;
  const binding = view === "face" || view === "fingerprint";
  const nativePage = binding || !!settings?.querySelector("[data-bio-methods]");
  const notice = settings?.querySelector(".bio-message") || element("p", "bio-message");
  notice.setAttribute("role", "status");
  // Keep verification errors full width, even when a locked method disappears.
  if (unlock) unlock.closest(".pinpad").append(notice);
  const retry = settings?.querySelector("[data-bio-retry]");
  const dialog = element("dialog", "bio-sheet");
  dialog.setAttribute("aria-labelledby", "bio-heading");
  document.body.append(dialog);
  let port, local, state, waiting, busy = false, seq = 0;
  let refreshPending = false;
  const unavailable = new Set();
  function tell(text = "", error = false) {
    notice.textContent = text;
    notice.classList.toggle("error", error);
    if (retry) retry.hidden = !error;
    if (error && settings) notice.scrollIntoView({ block: "nearest" });
  }

  async function api(endpoint, body = {}) {
    const timeout = new AbortController();
    const timer = setTimeout(() => timeout.abort(), 15000);
    try {
      const response = await fetch("/biometric/" + endpoint, {
        method: "POST", credentials: "same-origin", redirect: "error", signal: timeout.signal,
        headers: {"Content-Type": "application/json", "X-CSRF-Token": document.querySelector('meta[name="bio-csrf"]').content},
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(String(response.status));
      return await response.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function native(operation, method, nonce) {
    return new Promise((resolve, reject) => {
      if (!port || waiting) return reject(new Error("busy"));
      const id = ++seq;
      const timer = setTimeout(() => {
        waiting = null;
        reject(new Error("network"));
      }, operation === "sign" || operation === "bind" ? 70000 : 6000);
      waiting = data => {
        if (id !== data.id) return;
        waiting = null;
        clearTimeout(timer);
        if (data.error) reject(new Error(data.error));
        else resolve(data);
      };
      try {
        port.postMessage(JSON.stringify({ id, operation, method, nonce, english }));
      } catch (_) {
        waiting({ id, error: "network" });
      }
    });
  }

  function targetName(target) { return target.family + " / " + target.name; }
  function scope() {
    return { device: local.device, id: state.id || "", revision: state.revision || "" };
  }

  async function run(action) {
    if (busy) return;
    busy = true;
    tell();
    const pending = document.querySelectorAll(".bio button:enabled, .bio-action:enabled");
    pending.forEach(el => el.disabled = true);
    try {
      await action();
    } catch (e) {
      if (e.message !== "cancel") {
        tell(errors[e.message] || errors.network, true);
      }
    } finally {
      pending.forEach(el => el.disabled = false);
      busy = false;
      if (refreshPending) {
        refreshPending = false;
        run(refresh);
      }
    }
  }

  function sheet(title, description = "") {
    const heading = element("h2", "", title);
    heading.id = "bio-heading";
    heading.tabIndex = -1;
    heading.autofocus = true;
    dialog.replaceChildren(heading);
    if (description) dialog.append(element("p", "bio-note", description));
    dialog.onclose = () => dialog.replaceChildren();
  }
  const cancel = () => button("bio-cancel", t("取消", "Cancel"), () => dialog.close());
  function choose(choices, next) {
    if (choices.length === 1) return next(choices[0]);
    sheet(t("选择验证方式", "Choose verification"));
    for (const method of choices) {
      const option = button("bio-outline", methods[method], () => {
        dialog.onclose = () => { dialog.replaceChildren(); next(method); };
        dialog.close();
      });
      option.prepend(icon(method));
      dialog.append(option);
    }
    dialog.append(cancel());
    dialog.showModal();
  }

  function field(name, title, placeholder) {
    const label = element("label", "bio-field", title);
    const control = element("span");
    const input = element("input");
    input.name = name;
    input.placeholder = placeholder;
    input.required = name !== "title";
    input.type = name === "title" ? "text" : "password";
    input.maxLength = name === "pin" ? 6 : name === "title" ? 36 : 128;
    input.autocomplete = name === "password" ? "current-password" : "off";
    if (name === "pin") {
      input.inputMode = "numeric";
      input.pattern = "[0-9]{4,6}";
    }
    control.append(icon(name === "pin" ? "parent" : name === "title" ? "phone" : "lock"), input);
    label.append(control);
    return label;
  }

  function pair(label, value) {
    const row = element("div", "bio-pair", label);
    row.append(element("strong", "", value));
    return row;
  }

  function actions(container, submit, secondary, action, { method, danger = false } = {}) {
    const form = element("form");
    form.method = "post";
    const ok = element("button", "bio-submit" + (danger ? " danger" : ""), submit);
    ok.type = "submit";
    if (method) ok.prepend(icon(method));
    form.append(ok, button("bio-cancel", secondary, () => {
      if (container === dialog) dialog.close();
      else location.replace(settings.dataset.settingsUrl);
    }));
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (busy) return;
      const data = Object.fromEntries(new FormData(form));
      form.querySelectorAll("input[type=password]").forEach(input => { input.value = ""; });
      if (container === dialog) dialog.close();
      run(() => action(data));
    });
    container.append(form);
    return form;
  }

  function confirmParent(method) {
    const { family, parent } = settings.dataset;
    const name = methods[method];
    sheet(t("允许" + name + "解锁家长身份？", "Allow " + name.toLowerCase() + " to unlock this parent?"));
    dialog.append(pair(t("家庭", "Family"), family), pair(t("家长身份", "Parent"), parent));
    const all = state.methods.map(m => methods[m]).join(t("和", " and "));
    dialog.append(element("p", "bio-warning", t("本机已录入的" + all + "都可能进入该家长身份，并执行审核、加分或扣分等操作。",
      "All enrolled biometrics for " + all + " can unlock this parent profile to approve requests or change points.")));
    const form = actions(dialog, t("验证" + name + "并开启", "Verify and enable"), t("仅保留账号登录", "Keep account login only"),
      data => authenticate("enable", method, data), { method });
    form.prepend(field("pin", t("再次输入" + parent + "的家长 PIN", "Re-enter the parent PIN for " + parent), t("请输入 PIN", "Enter PIN")));
    dialog.showModal();
  }

  function renderBinding(blocked) {
    const box = settings.querySelector("[data-bio-bind]");
    const name = methods[view];
    const why = blocked || (state.methods.includes(view) ? t("已开启", "Already enabled") :
      local[view] !== "ready" ? errors[local[view]] || errors.unsupported : "");
    if (why) {
      box.replaceChildren(element("p", "bio-note", why));
      return;
    }
    // Never reuse consent for a different grant if permissions changed while away.
    const revision = state.revision || "";
    if (box.querySelector("form") && box.dataset.revision === revision) return;
    box.dataset.revision = revision;
    box.replaceChildren();
    const title = t(settings.dataset.parent + "的手机", settings.dataset.parent + "’s phone");
    const form = actions(box, t("继续验证" + name, "Verify " + name.toLowerCase()), t("暂不开启", "Not now"),
      data => authenticate("bind", view, { ...data, extend: state.target ? "yes" : "no",
        title: data.title?.trim() || title }), { method: view });
    const warning = element("div", "bio-warning");
    const risk = t("任何已录入的" + name + "都可能登录此账号。如果孩子也录入了" + name + "，请勿开启。",
      "Any enrolled " + name.toLowerCase() + " can sign in to this account. Do not enable if a child is also enrolled.");
    const extra = state.target ? t("此方式也将解锁「" + targetName(state.target) + "」的家长身份。",
      " This also unlocks the parent profile for " + targetName(state.target) + ".") : "";
    warning.append(element("strong", "", t("这台手机只由你使用吗？", "Is this your personal phone?")), risk + extra);
    const personal = element("label", "bio-personal");
    const check = element("input");
    check.type = "checkbox";
    check.name = "personal";
    check.required = true;
    check.value = "yes";
    personal.append(check, t("我确认只有本人可以使用这台手机上已录入的" + name + "。",
      "Only I can use the enrolled " + name.toLowerCase() + " on this phone."));
    form.prepend(field("password", t("账号密码", "Account password"), t("请输入账号密码", "Enter account password")),
      field("pin", t("当前家长 PIN", "Current parent PIN"), t("请输入 PIN", "Enter PIN")), warning, personal);
    if (!state.id) form.prepend(field("title", t("设备名称（选填）", "Device name (optional)"), title));
    settings.querySelector("[data-bio-privacy]").textContent = t("验证密码和 PIN 仅用于确认本次操作。Questly 不会保存" +
      (view === "face" ? "人脸" : "指纹") + "图像。", "Your password and PIN confirm this action only. Questly does not store biometric images.");
  }

  async function authenticate(action, method, data = {}) {
    if (action === "bind" && !local.device) local = await native("prepare");
    const { nonce } = await api("challenge", { ...scope(), action, method, ...data });
    let proof;
    try {
      proof = await native(action === "bind" ? "bind" : "sign", method, nonce);
    } catch (error) {
      if ((login || unlock) && ["expired", "locked", "missing"].includes(error.message)) {
        unavailable.add(method);
        renderEntry(readyMethods());
        if (login?.hidden) {
          login.replaceChildren(notice);
          login.hidden = false;
        }
      }
      throw error;
    }
    const result = await api("finish", { nonce, device: local.device, signature: proof.signature, publicKey: proof.publicKey });
    if (result.next) return location.replace(result.next);
    if (action === "bind") {
      try { sessionStorage.setItem("questly.bio.enabled", method); } catch (_) { /* Optional feedback. */ }
      return location.replace(settings.dataset.settingsUrl);
    }
    await refresh();
    tell(t("已开启家长解锁", "Parent unlock enabled"));
  }

  function renderEntry(ready) {
    const target = state.target;
    const method = ready.includes("fingerprint") ? "fingerprint" : ready[0];
    const word = methods[method];
    if (hint) {
      hint.hidden = !ready.length || target?.uid !== hint.dataset.bioHint;
      if (!hint.hidden) hint.textContent = t("可用" + word, word + " available");
      return;
    }
    if (unlock) {
      unlock.hidden = !ready.length || target?.uid !== unlock.dataset.bioUnlock;
      unlock.replaceChildren();
      if (unlock.hidden) return;
      const title = t("使用" + methods[method] + "解锁", "Unlock with " + methods[method].toLowerCase());
      const key = button("bio-action", "", () =>
        run(() => authenticate("unlock", method, { uid: target.uid })));
      key.setAttribute("aria-label", title);
      key.title = title;
      key.append(icon(method));
      unlock.append(key);
      return;
    }
    login.hidden = !ready.length;
    if (login.hidden) return;
    const action = target ? "direct" : "login";
    const title = t(word + (target ? "进入" : "登录"), word + " login") +
      " · " + (target ? targetName(target) : state.label);
    const trigger = button("bio-action", title, () =>
      run(() => authenticate(action, method, { uid: target?.uid || "" })));
    trigger.prepend(icon(method));
    login.replaceChildren(trigger, notice);
  }

  function toggle(method, label, note, checked, disabled, fn) {
    const item = button("bio-row", "", fn);
    const title = element("span", "", label);
    title.append(element("small", "", note));
    const badge = element("span", "account-icon");
    badge.append(icon(method === "parent" ? "lock" : method));
    item.append(badge, title);
    item.setAttribute("role", "switch");
    item.setAttribute("aria-checked", String(checked));
    item.disabled = disabled;
    return item;
  }

  function turnOff(method, label) {
    const last = method !== "parent" && state.methods.length === 1;
    const text = last ? t("最后一种方式关闭后，将同时解除本机绑定和家长解锁。", "This also removes the device binding and parent unlock.") :
      t("不会影响其他设备。", "Your other devices will not be affected.");
    sheet(t("关闭" + label + "？", "Turn off " + label + "?"), text);
    actions(dialog, t("确认关闭", "Turn off"), t("取消", "Cancel"), async () => {
      await api("disable", { ...scope(), method });
      if (method !== "parent") await native("clear", method);
      await refresh();
      tell(t("已关闭", "Disabled"));
    });
    dialog.showModal();
  }

  function renderSettings(ready) {
    const { family, parent, password, pin } = settings.dataset;
    const blocked = state.foreign ? t("本机已绑定其他账号。请先登录原账号并解除绑定。", "Unlink this phone from the previous account first.") :
      password !== "yes" ? t("请先为当前账号设置登录密码。", "Set an account password first.") :
      pin !== "yes" ? t("请先设置家长 PIN。", "Set your parent PIN first.") : "";
    if (binding) return renderBinding(blocked);
    settings.querySelectorAll(".bio-local, .bio-personal-note").forEach(el => { el.hidden = false; });
    const box = settings.querySelector("[data-bio-methods]");
    box.replaceChildren();
    for (const [method, name] of Object.entries(methods)) {
      const checked = !!state.methods?.includes(method);
      const canUse = local[method] === "ready";
      const label = t(name + "登录", name + " login");
      const note = blocked || (!canUse ? errors[local[method]] || errors.unsupported :
        checked ? t("用于登录当前账号", "Signs in to this account") : t("尚未开启", "Off"));
      box.append(toggle(method, label, note, checked, !checked && !!(blocked || !canUse), () => {
        if (checked) return turnOff(method, label);
        location.assign("?view=" + method);
      }));
    }
    const label = t("用生物识别解锁", "Unlock with biometrics");
    const who = state.target || { family, name: parent };
    const disabled = !state.target && (!!blocked || !ready.length);
    const caption = who.family + t(" · 家长", " · Parent ") + who.name;
    settings.querySelector("[data-bio-parent]").replaceChildren(toggle("parent", label, caption, !!state.target, disabled, () => {
      if (state.target) return turnOff("parent", label);
      choose(ready, confirmParent);
    }));
    settings.querySelector("[data-bio-explainer]").textContent = blocked || (disabled ?
      t("请先开启一种可用的快捷登录方式。", "Enable an available quick login method first.") :
      t("开启后，可用上方已启用的方式代替" + who.name + "的日常家长 PIN。",
        "Enabled methods can replace the usual parent PIN for " + who.name + "."));
    try {
      const method = sessionStorage.getItem("questly.bio.enabled");
      sessionStorage.removeItem("questly.bio.enabled");
      if (state.methods?.includes(method)) tell(t(methods[method] + "登录已开启", methods[method] + " login enabled"));
    } catch (_) { /* Storage may be unavailable. */ }
  }

  function lastUsed(iso) {
    const date = new Date(iso);
    const today = date.toDateString() === new Date().toDateString();
    const locale = t("zh-CN", "en");
    const prefix = today ? t("今天", "Today") : date.toLocaleDateString(locale, { month: "short", day: "numeric" });
    return prefix + " " + date.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  }

  function confirmRemove(device, name) {
    sheet(t("解除「" + name + "」的绑定？", "Unlink “" + name + "”?"),
      t("将关闭这台手机的快捷登录和已授权的家长解锁，并结束对应登录会话。其他设备不受影响。",
        "This turns off quick login and parent unlock and ends linked sessions on this phone only."));
    const form = actions(dialog, t("解除绑定并退出该设备", "Unlink and sign out"), t("取消", "Cancel"), async data => {
      let result;
      try {
        result = await api("remove", { id: device.id, ...data });
      } catch (error) {
        if (error.message === "404" || error.name === "AbortError" || error instanceof TypeError) {
          const devices = await listDevices();
          if (!devices.some(row => row.id === device.id)) {
            tell(t("已解除" + name + "的绑定", name + " unlinked"));
            return;
          }
        }
        throw error;
      }
      if (result.logout) return location.replace("/login");
      await listDevices();
      tell(t("已解除" + name + "的绑定", name + " unlinked"));
    }, { danger: true });
    form.prepend(field("password", t("输入当前账号密码", "Current account password"), t("请输入账号密码", "Enter account password")));
    dialog.showModal();
  }

  async function listDevices() {
    const { devices } = await api("devices");
    if (view === "biometric") {
      settings.querySelector(".bio-link small").textContent = devices.length ?
        t(devices.length + " 台设备可使用快捷登录", "Devices with quick login: " + devices.length) :
        t("暂无已绑定设备", "No linked devices");
      return devices;
    }
    const box = settings.querySelector("[data-bio-devices]");
    const current = state?.id;
    // The server already orders devices by last use. Keep that order after the local one.
    devices.sort((a, b) => Number(b.id === current) - Number(a.id === current));
    box.replaceChildren();
    if (!devices.length) box.append(element("p", "account-card bio-empty", t("暂无已绑定设备", "No linked devices")));
    for (const device of devices) {
      const item = element("section", "account-card bio-device");
      const duplicate = devices.some(other => other !== device && other.title === device.title);
      const name = device.title + (duplicate ? " · " + device.id.slice(-6) : "");
      const head = element("div", "bio-device-head");
      const badge = element("span", "account-icon");
      badge.append(icon("phone"));
      head.append(badge, element("strong", "", name), element("span", "bio-tag", current === device.id ?
        t("本机", "This phone") : t("其他设备", "Other device")));
      const enabled = device.methods.map(m => t(methods[m] + "登录", methods[m] + " login")).join(" / ");
      item.append(head, pair(t("已开启", "Enabled"), enabled),
        pair(t("解锁身份", "Unlocks"), device.target ? device.target.family + " · " + device.target.name : t("未授权", "Not authorized")),
        pair(t("最近使用", "Last used"), lastUsed(device.used)),
        button("bio-remove", t("解除绑定", "Unlink"), () => confirmRemove(device, name)));
      box.append(item);
    }
    return devices;
  }

  function readyMethods() {
    return (state.methods || []).filter(m => local[m] === "ready" && !unavailable.has(m));
  }

  async function refresh() {
    if (port) {
      local = await native("status");
      state = local.device ? await api("status", { device: local.device }) : { methods: [] };
      if (state.clear) {
        await native("forget");
        local.device = "";
      }
      const ready = readyMethods();
      if (!settings) renderEntry(ready);
      else if (view !== "devices") renderSettings(ready);
    }
    if (settings && !binding) await listDevices();
  }

  window.addEventListener("message", e => {
    if (!e.isTrusted || window !== window.top || e.data !== "questly-biometric-v1" || e.ports.length !== 1) return;
    if (e.source && (e.source !== window || e.origin !== location.origin)) return;
    if (view === "biometric" && !nativePage) return;
    port?.close();
    port = e.ports[0];
    port.onmessage = event => {
      if (typeof event.data !== "string") return;
      try { waiting?.(JSON.parse(event.data)); } catch (_) { /* Ignore unrelated messages. */ }
    };
    if (busy) refreshPending = true;
    else run(refresh);
  });
  if (settings && !binding) {
    // Give ArkWeb a chance to identify this phone before rendering the device list.
    if (navigator.userAgent.includes("QuestlyBiometric")) {
      setTimeout(() => { if (!port) run(refresh); }, 500);
    } else run(refresh);
  }
  if (nativePage) setTimeout(() => {
    if (!port) tell(t("未连接到手机验证服务，请重新加载。", "Phone verification unavailable. Please reload."), true);
  }, 6000);
  retry?.addEventListener("click", () => nativePage && !port ? location.reload() : run(refresh));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !busy && !dialog.open) run(refresh);
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
  });
})();
