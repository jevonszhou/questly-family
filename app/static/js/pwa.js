(() => {
  "use strict";
  const find = selector => document.querySelector(selector);
  const help = find("[data-install-help]");
  const status = find("[data-install-status]");
  const install = find("[data-install]");
  const check = find("[data-check-update]");
  const banner = find("[data-update]");
  const say = message => { if (status) status.textContent = message; };
  const installed = () => window.matchMedia("(display-mode: standalone)").matches || navigator.standalone;
  if (!window.isSecureContext || !("serviceWorker" in navigator)) {
    if (help) help.textContent = "请使用支持安装的浏览器，通过可信的 HTTPS 地址访问家庭服务器。";
    return;
  }
  if (document.body.dataset.pwa !== "on") {
    navigator.serviceWorker.getRegistration("/").then(reg => {
      if (reg?.active && new URL(reg.active.scriptURL).pathname === "/service-worker.js") return reg.update();
    }).catch(() => {});
    return;
  }
  if (document.body.dataset.client === "harmony") return;
  const markInstalled = () => {
    if (help) help.textContent = "已安装。可从本机主屏幕打开家庭积分。";
    if (install) install.hidden = true;
  };
  if (installed()) markInstalled();
  window.addEventListener("appinstalled", markInstalled);
  window.addEventListener("beforeinstallprompt", event => {
    if (!install || installed()) return;
    event.preventDefault();
    install.hidden = false;
    install.onclick = async () => {
      install.hidden = true;
      try {
        await event.prompt();
        if ((await event.userChoice).outcome === "dismissed") say("已取消，可稍后从浏览器菜单安装。");
      } catch { say("请从浏览器菜单安装。"); }
    };
  });

  let activating = false;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (activating) location.replace(location.href);
  });
  const offer = reg => {
    if (!reg.waiting || !navigator.serviceWorker.controller) return;
    banner.hidden = false;
    find("[data-defer-update]").onclick = () => { banner.hidden = true; };
    find("[data-apply-update]").onclick = () => {
      if (!navigator.onLine || document.querySelector('[aria-busy="true"]')) return;
      if (!reg.waiting) return location.replace(location.href);
      activating = true;
      reg.waiting.postMessage("questly:activate");
    };
  };
  navigator.serviceWorker.register("/service-worker.js", { scope: "/", updateViaCache: "none" })
    .then(reg => {
      offer(reg);
      const watch = () => {
        const worker = reg.installing;
        worker?.addEventListener("statechange", () => {
          if (worker.state === "installed") offer(reg);
          if (worker.state === "redundant") say("更新未完成，请稍后重试。");
        });
      };
      watch();
      reg.addEventListener("updatefound", watch);
      if (check) {
        check.hidden = false;
        check.onclick = async () => {
          check.disabled = true;
          try {
            await reg.update();
            offer(reg);
            say(reg.waiting ? "已有可用更新。" : reg.installing ? "正在准备更新…" : "已是最新版本。");
          } catch { say("未能连接服务器，请稍后重试。"); }
          finally { check.disabled = false; }
        };
      }
    }).catch(() => say("暂时无法启用离线功能，请检查网络和证书。"));
})();
