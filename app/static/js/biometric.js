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

  const notice = settings?.querySelector(".bio-message") || element("p", "bio-message");
  notice.setAttribute("role", "status");
  const retry = settings?.querySelector("[data-bio-retry]");
  const dialog = element("dialog", "bio-sheet");
  dialog.setAttribute("aria-labelledby", "bio-heading");
  document.body.append(dialog);
  let port, local, state, waiting, busy = false, seq = 0;
  function tell(text = "", error = false) {
    notice.textContent = text;
    notice.classList.toggle("error", error);
    if (retry) retry.hidden = !error;
    if (error && settings?.open) notice.scrollIntoView({ block: "center" });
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
    }
  }

  function sheet(title, description = "") {
    const heading = element("h2", "", title);
    heading.id = "bio-heading";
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

  function confirmChange(title, description, warning, submit, fields, action, danger = false) {
    sheet(title, description);
    if (warning) dialog.append(element("p", "bio-warning", warning));
    const form = element("form");
    form.method = "dialog";
    for (const name of fields) {
      const input = element("input");
      input.name = name;
      input.required = true;
      const label = element("label");
      if (name === "title") {
        input.type = "text";
        input.maxLength = 36;
        input.autocomplete = "off";
        input.placeholder = "HarmonyOS";
        input.required = false;
        label.append(t("设备名称（选填）", "Device name (optional)"), input);
      } else if (name === "personal") {
        input.type = "checkbox";
        input.value = "yes";
        label.className = "bio-personal";
        label.append(input, t("我确认只有本人能使用本机已录入的生物特征。", "Only I can use the biometrics enrolled on this device."));
      } else {
        input.type = "password";
        input.autocomplete = name === "pin" ? "off" : "current-password";
        input.maxLength = name === "pin" ? 6 : 128;
        if (name === "pin") {
          input.inputMode = "numeric";
          input.pattern = "[0-9]{4,6}";
        }
        label.append(name === "pin" ? t("当前家长 PIN", "Current parent PIN") : t("账号密码", "Account password"), input);
      }
      form.append(label);
    }
    const ok = element("button", "bio-submit" + (danger ? " danger" : ""), submit);
    ok.type = "submit";
    form.append(ok, cancel());
    form.addEventListener("submit", event => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      form.reset();
      dialog.close();
      run(() => action(data));
    });
    dialog.append(form);
    dialog.showModal();
  }

  async function authenticate(action, method, data = {}) {
    if (action === "bind" && !local.device) local = await native("prepare");
    const { nonce } = await api("challenge", { ...scope(), action, method, ...data });
    const proof = await native(action === "bind" ? "bind" : "sign", method, nonce);
    const result = await api("finish", { nonce, device: local.device, signature: proof.signature, publicKey: proof.publicKey });
    if (result.next) return location.replace(result.next);
    await refresh();
    tell(t("已开启", "Enabled"));
  }

  function renderEntry(ready) {
    const target = state.target;
    if (hint) {
      hint.hidden = !ready.length || target?.uid !== hint.dataset.bioHint;
      if (!hint.hidden) hint.textContent = t("可用生物识别", "Biometrics available");
      return;
    }
    const el = login || unlock;
    el.hidden = !ready.length || (unlock && target?.uid !== unlock.dataset.bioUnlock);
    if (el.hidden) return;
    const word = ready.length === 1 ? methods[ready[0]] : t("生物识别", "Biometrics");
    const action = unlock ? "unlock" : target ? "direct" : "login";
    const title = unlock ? t("使用" + word + "解锁", "Unlock · " + word) :
      t(word + (target ? "进入" : "登录"), word + " login") + " · " + (target ? targetName(target) : state.label);
    const trigger = button("bio-action", title, () => choose(ready, method =>
      run(() => authenticate(action, method, { uid: target?.uid || "" }))));
    trigger.prepend(icon(ready.length === 1 ? ready[0] : "parent"));
    el.replaceChildren(trigger, notice);
  }

  function toggle(method, label, note, checked, disabled, fn) {
    const item = button("bio-row", "", fn);
    const title = element("span", "", label);
    title.append(element("small", "", note));
    item.append(icon(method), title);
    item.setAttribute("role", "switch");
    item.setAttribute("aria-checked", String(checked));
    item.disabled = disabled;
    return item;
  }

  function turnOff(method, label) {
    const last = method !== "parent" && state.methods.length === 1;
    const text = last ? t("最后一种方式关闭后，将同时解除本机绑定和家长解锁。", "This also removes the device binding and parent unlock.") :
      t("不会影响其他设备。", "Your other devices will not be affected.");
    confirmChange(t("关闭", "Turn off ") + label + "?", text, "", t("确认关闭", "Turn off"), [], async () => {
      await api("disable", { ...scope(), method });
      if (method !== "parent") await native("clear", method);
      await refresh();
      tell(t("已关闭", "Disabled"));
    });
  }

  function renderSettings(ready) {
    const who = settings.dataset.family + " / " + settings.dataset.parent;
    const localBlock = settings.querySelector(".bio-local");
    localBlock.hidden = false;
    const box = localBlock.querySelector("[data-bio-methods]");
    const parent = localBlock.querySelector("[data-bio-parent]");
    parent.hidden = false;
    parent.previousElementSibling.hidden = false;
    box.replaceChildren();
    if (state.foreign || settings.dataset.password !== "yes") {
      parent.hidden = true;
      parent.previousElementSibling.hidden = true;
      box.append(element("p", "bio-note", state.foreign ?
        t("本机已绑定其他账号。请先登录原账号并解除绑定。", "Remove the previous account’s binding before linking this device.") :
        t("请先为当前账号设置登录密码。", "Set an account password first.")));
      return;
    }
    for (const [method, name] of Object.entries(methods)) {
      const checked = state.methods.includes(method);
      const canUse = local[method] === "ready";
      const label = t(name + "登录", name + " login");
      const note = canUse ? (checked ? t("已开启", "Enabled") : t("尚未开启", "Off")) : errors[local[method]];
      box.append(toggle(method, label, note, checked, !checked && !canUse, () => {
        if (checked) return turnOff(method, label);
        const risk = t("本机所有已录入的" + name + "都可能登录你的账号。共用设备请勿开启。",
          "Any enrolled " + name.toLowerCase() + " can sign in. Do not enable on a shared phone.");
        const extra = state.target ? t("此方式也将解锁家长身份。", " This will also unlock the parent profile.") : "";
        const fields = ["password", "pin", "personal"];
        if (!state.id) fields.unshift("title");
        confirmChange(t("开启", "Enable ") + label, who, risk + extra,
          t("验证" + name + "并开启", "Verify and enable"), fields,
          data => authenticate("bind", method, { ...data, extend: state.target ? "yes" : "no",
            title: data.title || "HarmonyOS" }));
      }));
    }
    const label = t("用生物识别解锁", "Unlock with biometrics");
    parent.replaceChildren(toggle("parent", label, state.target ? targetName(state.target) :
      ready.length ? who : t("请先开启一种快捷登录方式。", "Enable a login method first."),
      !!state.target, !state.target && !ready.length, () => {
        if (state.target) return turnOff("parent", label);
        choose(ready, method => confirmChange(t("允许解锁家长身份？", "Allow parent unlock?"), who,
          t("本机已开启的识别方式可代替此家长的日常 PIN，允许审核、加分和扣分。", "Enabled methods can replace this parent’s PIN and allow approvals and point changes."),
          t("验证并开启", "Verify and enable"), ["pin"],
          data => authenticate("enable", method, data)));
      }));
  }

  async function listDevices() {
    const box = settings.querySelector("[data-bio-devices]");
    const { devices } = await api("devices");
    const current = state?.id;
    devices.sort((a, b) => Number(b.id === current) - Number(a.id === current));
    box.replaceChildren();
    if (!devices.length) box.append(element("p", "bio-note", t("暂无已绑定设备", "No linked devices")));
    for (const device of devices) {
      const item = element("div", "bio-device");
      const name = device.title + " · " + device.id.slice(-6);
      item.append(element("strong", "", name + (current === device.id ? t("（本机）", " (this device)") : "")));
      item.append(element("small", "", device.methods.map(m => methods[m]).join(" / ")));
      item.append(element("small", "", device.target ? targetName(device.target) :
        t("未授权家长解锁", "Parent unlock off")));
      item.append(element("small", "", t("最近使用 ", "Last used ") + new Date(device.used).toLocaleString()));
      item.append(button("bio-remove", t("解除绑定", "Unlink"), () => {
        confirmChange(t("解除绑定并退出该设备？", "Unlink and sign out?"), name,
          t("将撤销该设备的快捷登录和家长解锁，结束关联会话。其他设备不受影响。",
            "This ends linked sessions and removes both shortcuts on this device only."),
          t("解除绑定", "Unlink device"), ["password"], async data => {
            const result = await api("remove", { id: device.id, ...data });
            if (result.logout) return location.replace("/login");
            await listDevices();
            tell(t("已解除绑定", "Device unlinked"));
          }, true);
      }));
      box.append(item);
    }
  }

  async function refresh() {
    if (port) {
      local = await native("status");
      state = local.device ? await api("status", { device: local.device }) : { methods: [] };
      if (state.clear) {
        await native("forget");
        local.device = "";
      }
      const ready = (state.methods || []).filter(m => local[m] === "ready");
      if (settings) renderSettings(ready);
      else renderEntry(ready);
    }
    if (settings?.open) await listDevices();
  }

  window.addEventListener("message", e => {
    if (!e.isTrusted || window !== window.top || e.data !== "questly-biometric-v1" || e.ports.length !== 1) return;
    if (e.source && (e.source !== window || e.origin !== location.origin)) return;
    port?.close();
    port = e.ports[0];
    port.onmessage = event => {
      if (typeof event.data !== "string") return;
      try { waiting?.(JSON.parse(event.data)); } catch (_) { /* Ignore unrelated messages. */ }
    };
    run(refresh);
  });
  settings?.addEventListener("toggle", () => {
    if (settings.open) run(refresh);
  });
  retry?.addEventListener("click", () => run(refresh));
  window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
  });
})();

