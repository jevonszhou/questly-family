/* Questly — small, dependency-free interactions. */
(function () {
  "use strict";

  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if (window.visualViewport && document.body.hasAttribute("data-family-layout")) {
    const keyboard = () => document.body.classList.toggle("keyboard-open",
      innerHeight - window.visualViewport.height > 130 &&
      document.activeElement.matches("input,textarea,[contenteditable]"));
    window.visualViewport.addEventListener("resize", keyboard);
    document.addEventListener("focusin", keyboard);
    document.addEventListener("focusout", keyboard);
  }

  const navToggle = document.querySelector("[data-nav-toggle]");
  if (navToggle) {
    const nav = document.getElementById(navToggle.getAttribute("aria-controls"));
    const toggles = Array.from(document.querySelectorAll("[data-nav-toggle], [data-dock-more]"));
    let trigger = navToggle;
    const setOpen = function (open) {
      nav.classList.toggle("is-open", open);
      toggles.forEach(button => button.setAttribute("aria-expanded", String(open)));
    };
    const closeNav = () => setOpen(false);
    toggles.forEach(button => button.addEventListener("click", function () {
      trigger = button;
      setOpen(!nav.classList.contains("is-open"));
      if (button.hasAttribute("data-dock-more") && nav.classList.contains("is-open")) {
        nav.querySelector("a")?.focus({ preventScroll: true });
      }
    }));
    document.addEventListener("click", function (event) {
      if (!nav.contains(event.target) && !toggles.some(button => button.contains(event.target))) closeNav();
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && nav.classList.contains("is-open")) {
        closeNav();
        trigger.focus();
      }
    });
    window.addEventListener("resize", function () {
      if (window.innerWidth > 1080) closeNav();
    });
  }

  document.querySelectorAll("[data-language-select]").forEach(function (select) {
    select.addEventListener("change", function () {
      select.form.requestSubmit();
    });
  });

  /* ---------------------------------------------------------------- confirm
     Any button with data-confirm asks before it submits. */
  document.addEventListener("click", function (e) {
    const btn = e.target.closest("[data-confirm]");
    if (btn && !window.confirm(btn.getAttribute("data-confirm"))) {
      e.preventDefault();
      e.stopPropagation();
    }
  });

  /* ------------------------------------------------------- dismiss flashes */
  document.addEventListener("click", function (e) {
    const x = e.target.closest("[data-dismiss]");
    if (x) x.closest(".flash").remove();
  });

  function expireFlashes(root) {
    root.querySelectorAll(".flash").forEach(function (flash) {
      setTimeout(function () {
        if (!flash.isConnected) return;
        flash.style.transition = "opacity .4s, transform .4s";
        flash.style.opacity = "0";
        flash.style.transform = "translateY(-8px)";
        setTimeout(() => flash.remove(), 400);
      }, 6000);
    });
  }
  expireFlashes(document);

  /* ----------------------------------------------------- double-submit guard
     Stops an excited kid tapping "Buy" or "Done!" three times. */
  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented) return;
    const buttons = event.target.querySelectorAll('button[type="submit"], button:not([type])');
    setTimeout(function () {
      if (event.defaultPrevented) return;
      buttons.forEach(function (b) {
        b.disabled = true;
        b.style.opacity = ".6";
      });
    }, 0);
  });

  /* ----------------------------------------------------------- balance count */
  const counter = document.querySelector("[data-count]");
  if (counter && !reduceMotion) {
    const target = parseInt(counter.getAttribute("data-count"), 10) || 0;
    if (target > 0 && target < 100000) {
      const start = performance.now();
      const initialCount = counter.dataset.count;
      const duration = Math.min(900, 260 + target * 6);
      counter.textContent = "0";
      requestAnimationFrame(function step(now) {
        if (counter.dataset.count !== initialCount) return;
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 3);
        counter.textContent = Math.round(target * eased).toString();
        if (t < 1) requestAnimationFrame(step);
      });
    }
  }

  /* -------------------------------------------------------------- PIN pad */
  const pinForm = document.getElementById("pinform");
  if (pinForm) {
    const value = document.getElementById("pin-value");
    const dots = Array.from(document.querySelectorAll("#pin-dots span"));
    let entered = "";

    function render() {
      value.value = entered;
      dots.forEach(function (dot, i) {
        dot.classList.toggle("is-on", i < entered.length);
      });
    }

    function push(digit) {
      if (entered.length >= dots.length) return;
      entered += digit;
      render();
    }

    document.querySelectorAll(".key[data-key]").forEach(function (key) {
      key.addEventListener("click", function () {
        const k = key.getAttribute("data-key");
        if (k === "clear") { entered = ""; render(); }
        else push(k);
      });
    });

    document.addEventListener("keydown", function (e) {
      if (e.key >= "0" && e.key <= "9") push(e.key);
      else if (e.key === "Backspace") { entered = entered.slice(0, -1); render(); }
    });

    render();
  }

  /* --------------------------------------------- reward stock mode rows
     Show only the controls belonging to the selected stock mode. Works for
     any number of reward forms on the page. */
  function initStockRows(root) {
    root.querySelectorAll(".stockbox").forEach(function (box) {
      const radios = box.querySelectorAll('input[name="stock_mode"]');
      const rows = box.querySelectorAll(".stockbox__row");

      function sync() {
        const chosen = box.querySelector('input[name="stock_mode"]:checked');
        const mode = chosen ? chosen.value : "unlimited";
        rows.forEach(function (row) {
          row.classList.toggle("is-shown", row.dataset.when === mode);
        });
      }

      radios.forEach(function (r) { r.addEventListener("change", sync); });
      sync();
    });
  }
  initStockRows(document);
  document.addEventListener("questly:content", function (event) {
    expireFlashes(event.target);
    initStockRows(event.target);
    if (event.detail?.celebrate) {
      document.querySelector("[data-celebrate]")?.remove();
      const toast = document.createElement("div");
      toast.className = "toast-pop";
      toast.dataset.celebrate = "";
      toast.setAttribute("role", "status");
      toast.textContent = event.detail.celebrate;
      document.body.appendChild(toast);
      showCelebration(toast);
    }
  });

  /* ------------------------------------------- notification channel fields
     Show only the fields belonging to the chosen channel type. */
  document.querySelectorAll(".addchan").forEach(function (box) {
    const radios = box.querySelectorAll('input[name="type"]');
    const groups = box.querySelectorAll(".chanfields");

    function sync() {
      const chosen = box.querySelector('input[name="type"]:checked');
      const kind = chosen ? chosen.value : null;
      groups.forEach(function (g) {
        const on = g.dataset.when === kind;
        g.classList.toggle("is-shown", on);
        // Don't submit (or validate) fields for the types you didn't pick.
        g.querySelectorAll("input").forEach(function (i) { i.disabled = !on; });
      });
    }

    radios.forEach(function (r) { r.addEventListener("change", sync); });
    sync();
  });

  /* -------------------------------------------------- Signal group picker
     Group ids are long base64 strings; ask the bridge and let people click. */
  document.querySelectorAll(".grouppick").forEach(function (box) {
    const button = box.querySelector("[data-find-groups]");
    const status = box.querySelector("[data-groups-status]");
    const list = box.querySelector("[data-groups-list]");
    const fields = box.closest(".chanfields");

    function field(name) {
      return fields.querySelector('[name="signal__' + name + '"]');
    }

    button.addEventListener("click", async function () {
      status.textContent = "Asking the bridge\u2026";
      list.hidden = true;
      list.innerHTML = "";

      const body = new URLSearchParams({
        api_url: field("api_url").value.trim(),
        number: field("number").value.trim()
      });

      let data;
      try {
        const res = await fetch(box.dataset.groupsUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-CSRF-Token": document.querySelector('[name="_csrf"]').value
          },
          body: body
        });
        data = await res.json();
      } catch (err) {
        status.textContent = "Couldn't ask the bridge — is the URL right?";
        return;
      }

      if (data.error) { status.textContent = data.error; return; }

      status.textContent = "Tap one to add it:";
      data.groups.forEach(function (g) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "groupchip";
        chip.textContent = g.name;
        chip.addEventListener("click", function () {
          const input = field("recipients");
          const have = input.value.split(",").map(s => s.trim()).filter(Boolean);
          if (!have.includes(g.id)) have.push(g.id);
          input.value = have.join(", ");
          chip.classList.add("is-added");
        });
        list.appendChild(chip);
      });
      list.hidden = false;
    });
  });

  /* ------------------------------------------------------------- celebrate */
  const toast = document.querySelector("[data-celebrate]");
  if (toast) showCelebration(toast);

  let burstFrame;
  function showCelebration(toast) {
    burst();
    setTimeout(function () {
      toast.classList.add("is-going");
      setTimeout(() => toast.remove(), 400);
    }, 3600);
  }

  function burst() {
    const canvas = document.getElementById("confetti");
    if (!canvas || reduceMotion) return;

    cancelAnimationFrame(burstFrame);
    const ctx = canvas.getContext("2d");
    const dpr = window.devicePixelRatio || 1;
    canvas.width = window.innerWidth * dpr;
    canvas.height = window.innerHeight * dpr;
    ctx.scale(dpr, dpr);
    canvas.style.display = "block";

    const colours = ["#7c4dff", "#ff4d94", "#12d6a0", "#28c8f5", "#ffb300", "#ff7043"];
    const pieces = [];
    const count = window.innerWidth < 600 ? 70 : 120;

    for (let i = 0; i < count; i++) {
      pieces.push({
        x: window.innerWidth / 2 + (Math.random() - 0.5) * 220,
        y: -20 - Math.random() * 120,
        w: 7 + Math.random() * 7,
        h: 9 + Math.random() * 9,
        vx: (Math.random() - 0.5) * 5,
        vy: 2.5 + Math.random() * 4,
        spin: (Math.random() - 0.5) * 0.28,
        angle: Math.random() * Math.PI * 2,
        colour: colours[(Math.random() * colours.length) | 0]
      });
    }

    const started = performance.now();
    (function frame(now) {
      const elapsed = now - started;
      ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);

      pieces.forEach(function (p) {
        p.x += p.vx;
        p.y += p.vy;
        p.vy += 0.055;
        p.angle += p.spin;

        ctx.save();
        ctx.translate(p.x, p.y);
        ctx.rotate(p.angle);
        ctx.globalAlpha = elapsed > 2600 ? Math.max(0, 1 - (elapsed - 2600) / 800) : 1;
        ctx.fillStyle = p.colour;
        ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
        ctx.restore();
      });

      if (elapsed < 3400) {
        burstFrame = requestAnimationFrame(frame);
      } else {
        ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
        canvas.style.display = "none";
      }
    })(started);
  }
})();

document.addEventListener("input", event => {
  const form = event.target.closest("[data-wallet]");
  if (!form || event.target.name !== "amount") return;
  const balance = Number(form.dataset.wallet);
  const amount = event.target.valueAsNumber;
  const valid = event.target.validity.valid && Number.isInteger(amount);
  form.querySelector(".wallet-preview").textContent = valid
    ? "加分后 " + (balance + amount) + " 分 · " +
      (amount > balance ? "可用积分不足，无法扣分" : "扣分后 " + (balance - amount) + " 分")
    : "当前余额 " + balance + " 分";
});
document.addEventListener("submit", event => {
  const form = event.target;
  if (!form.matches("[data-wallet]") || event.submitter?.name === "amount") return;
  const amount = form.querySelector('input[name="amount"]').valueAsNumber;
  const delta = event.submitter?.name === "negate" ? -amount : amount;
  const after = Number(form.dataset.wallet) + delta;
  if (!Number.isInteger(amount) || amount < 1 || after < 0) {
    form.querySelector(".wallet-preview").textContent = after < 0 ? "可用积分不足" : "请输入积分数";
    event.preventDefault();
  } else if (!window.confirm(form.dataset.owner + " 变动 " + delta + " 分，预计余额 " + after + " 分。确认记账？")) {
    event.preventDefault();
  }
});
