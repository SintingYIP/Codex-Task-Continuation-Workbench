(() => {
  "use strict";

  const form = document.getElementById("login-form");
  const password = document.getElementById("mobile-password");
  const submit = document.getElementById("login-submit");
  const error = document.getElementById("login-error");
  const toggle = document.getElementById("toggle-password");

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  toggle.addEventListener("click", () => {
    const showing = password.type === "text";
    password.type = showing ? "password" : "text";
    toggle.textContent = showing ? "显示" : "隐藏";
    toggle.setAttribute("aria-label", showing ? "显示密码" : "隐藏密码");
    toggle.setAttribute("aria-pressed", showing ? "false" : "true");
    password.focus();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    showError("");
    const value = password.value;
    if (!value) {
      showError("请输入手机访问密码");
      password.focus();
      return;
    }
    submit.disabled = true;
    submit.textContent = "正在验证…";
    try {
      const response = await fetch("/api/mobile/login", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ password: value }),
        credentials: "same-origin",
      });
      let payload = {};
      try { payload = await response.json(); } catch (_error) { /* handled below */ }
      if (!response.ok) {
        password.value = "";
        showError(payload.error || `登录失败（HTTP ${response.status}）`);
        submit.disabled = false;
        submit.textContent = "进入工作台";
        password.focus();
        return;
      }
      submit.textContent = "验证成功，正在进入…";
      window.location.replace("/");
    } catch (_error) {
      showError("无法连接工作台，请确认手机与电脑在同一个家庭 Wi‑Fi。");
      submit.disabled = false;
      submit.textContent = "进入工作台";
    }
  });
})();
