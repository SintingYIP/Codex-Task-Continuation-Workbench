(() => {
  "use strict";

  const tokenMeta = document.querySelector('meta[name="cqc-token"]');
  const API_TOKEN = tokenMeta ? tokenMeta.content : "";
  const MOBILE_MODE = (document.querySelector('meta[name="cqc-mobile"]') || {}).content === "true";
  const $ = (id) => document.getElementById(id);
  const state = { data: null, busy: false, connectionError: "", refreshTimer: null };

  const escapeHtml = (value) => String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");

  async function api(path, options = {}) {
    const headers = { "Accept": "application/json", "X-CQC-Token": API_TOKEN };
    if (options.body) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch(path, { ...options, headers: { ...headers, ...(options.headers || {}) } });
    } catch (_error) {
      throw new Error("无法连接本机后台，请确认监视任务仍在运行");
    }
    let payload = {};
    try { payload = await response.json(); } catch (_error) { /* non-JSON error page */ }
    if (response.status === 401) {
      window.location.reload();
      throw new Error("手机登录已过期，正在返回登录页");
    }
    if (!response.ok) {
      throw new Error(payload.error || `请求失败（HTTP ${response.status}）`);
    }
    return payload;
  }

  let toastTimer = null;
  function toast(message, isError = false) {
    const node = $("toast");
    node.textContent = message;
    node.classList.toggle("is-error", isError);
    node.classList.add("is-visible");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => node.classList.remove("is-visible"), 3600);
  }

  function formatTime(epochSeconds, withYear = null) {
    if (!epochSeconds) return "—";
    const date = new Date(Number(epochSeconds) * 1000);
    if (Number.isNaN(date.getTime())) return "—";
    const includeYear = withYear === null ? date.getFullYear() !== new Date().getFullYear() : withYear;
    return new Intl.DateTimeFormat("zh-CN", {
      ...(includeYear ? { year: "numeric" } : {}),
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
  }

  function formatShort(epochSeconds) {
    if (!epochSeconds) return "—";
    return formatTime(epochSeconds, new Date(Number(epochSeconds) * 1000).getFullYear() !== new Date().getFullYear());
  }

  function countdownText(epochSeconds) {
    if (!epochSeconds) return "尚未获知";
    let remaining = Math.max(0, Number(epochSeconds) - Math.floor(Date.now() / 1000));
    if (remaining <= 0) return "已到计划时间 · 等待快照确认";
    const days = Math.floor(remaining / 86400);
    remaining %= 86400;
    const hours = Math.floor(remaining / 3600);
    remaining %= 3600;
    const minutes = Math.floor(remaining / 60);
    const seconds = remaining % 60;
    if (days > 0) return `${days} 天 ${hours} 小时 ${minutes} 分后`;
    if (hours > 0) return `${hours} 小时 ${minutes} 分 ${seconds} 秒后`;
    return `${minutes} 分 ${seconds} 秒后`;
  }

  function updateCountdowns() {
    document.querySelectorAll("[data-epoch]").forEach((node) => {
      const epoch = Number(node.dataset.epoch || 0);
      node.textContent = countdownText(epoch);
    });
  }

  function renderWatcher(data) {
    const watcher = data.watcher;
    const pill = $("watcher-pill");
    pill.className = "watcher-pill";
    let tone = "is-starting";
    if (data.paused) tone = "is-paused";
    else if (watcher.effective_status === "running") tone = "";
    else if (watcher.effective_status === "degraded" || watcher.effective_status === "starting") tone = "is-degraded";
    else tone = "is-stopped";
    if (tone) pill.classList.add(tone);
    $("watcher-label").textContent = data.paused ? "后台运行中 · 自动发送已暂停" : watcher.label;

    const button = $("pause-button");
    button.disabled = state.busy;
    button.classList.toggle("is-paused", data.paused);
    button.setAttribute("aria-pressed", data.paused ? "true" : "false");
    $("pause-label").textContent = data.paused ? "恢复自动发送" : "暂停自动发送";
    $("logout-button").hidden = !MOBILE_MODE;
    const codexMissing = watcher.last_error_code === "CodexNotFoundError";
    $("add-thread").disabled = codexMissing;
    $("add-name").disabled = codexMissing;
    $("add-submit").disabled = state.busy || codexMissing;
    $("codex-availability").hidden = !codexMissing;
  }

  function renderBanner(data) {
    const banner = $("banner");
    let message = "";
    let kind = "is-info";
    const watcher = data.watcher;
    const mobile = data.mobile || {};
    const mobileWaiting = mobile.enabled && ["retrying", "disabled", "stopped"].includes(mobile.runtime_status);
    if (state.connectionError) {
      message = state.connectionError;
      kind = "is-danger";
    } else if (mobileWaiting) {
      message = `手机入口暂未就绪：${mobile.runtime_error || "WLAN 地址尚未就绪"}。后台会自动重试，无需重启；本机工作台和额度监测正常。`;
      kind = "is-danger";
    } else if (watcher.last_error_code === "CodexNotFoundError") {
      message = "尚未检测到 Codex。工作台仍可使用，但暂时无法读取实时额度或添加对话。请先安装并登录 Codex；后台会自动重试，无需重装本工具。";
      kind = "";
    } else if (data.paused) {
      message = "自动发送已暂停。额度仍会继续监测、记录重置时间；恢复前不会发送新的「继续」。";
      kind = "";
    } else if (watcher.effective_status === "degraded") {
      message = `额度读取暂时失败：${watcher.last_error || "Codex 未返回可用快照"}。后台会重试，不会猜测重置。`;
      kind = "is-danger";
    } else if (watcher.effective_status === "stopped") {
      message = "后台心跳已过期，额度监测可能已经停止。请关闭后重新打开工作台；如仍失败，请重新安装或查看后台日志。";
      kind = "is-danger";
    } else if (data.targets.length === 0) {
      message = "自动续跑名单为空。添加一个已有的本地 Codex 对话后，它才会在额度耗尽并恢复时收到「继续」。";
      kind = "";
    } else if (data.snapshot && !data.snapshot.usable) {
      message = "当前 Codex 额度受限。后台正在等待服务端以新快照确认恢复，期间不会发送「继续」。";
      kind = "";
    }
    banner.hidden = !message;
    banner.className = `banner ${kind}`.trim();
    banner.textContent = message;
  }

  function renderQuota(data) {
    const snapshot = data.snapshot;
    $("quota-observed").textContent = snapshot
      ? `最新快照 ${formatTime(snapshot.observed_at)} · ${String(snapshot.limit_id || "codex").toUpperCase()}`
      : "等待首次额度快照";

    for (const item of [
      { kind: "five_hour", suffix: "five" },
      { kind: "weekly", suffix: "weekly" },
    ]) {
      const card = $(`card-${item.suffix}`);
      const badge = $(`badge-${item.suffix}`);
      const window = snapshot && snapshot.windows ? snapshot.windows[item.kind] : null;
      if (!window) {
        card.classList.add("is-empty");
        card.classList.remove("is-exhausted");
        badge.className = "quota-badge is-empty";
        badge.textContent = "等待数据";
        $(`remaining-${item.suffix}`).textContent = "—";
        $(`used-${item.suffix}`).textContent = "—";
        $(`reset-${item.suffix}`).textContent = "等待快照";
        $("meter-" + item.suffix).style.width = "0%";
        const countNode = $(`countdown-${item.suffix}`);
        countNode.dataset.epoch = "";
        countNode.textContent = "尚未获知";
        continue;
      }
      card.classList.remove("is-empty");
      const used = Math.max(0, Number(window.used_percent));
      const exhausted = Boolean(window.exhausted) || used >= 100;
      const remaining = Math.max(0, 100 - Math.min(100, used));
      card.classList.toggle("is-exhausted", exhausted);
      badge.className = `quota-badge${exhausted ? " is-exhausted" : ""}`;
      badge.textContent = exhausted ? "已耗尽" : "可用";
      $(`remaining-${item.suffix}`).textContent = String(Math.round(remaining));
      $(`used-${item.suffix}`).textContent = String(Math.round(used));
      $("meter-" + item.suffix).style.width = `${Math.min(100, used)}%`;
      $(`reset-${item.suffix}`).textContent = formatTime(window.resets_at);
      const countNode = $(`countdown-${item.suffix}`);
      countNode.dataset.epoch = String(window.resets_at);
      countNode.textContent = countdownText(window.resets_at);
    }
  }

  function targetStatusClass(code) {
    if (["pending_add", "retry_wait", "adding_unknown", "queued"].includes(code)) return "state-sending";
    if (code === "delivered") return "state-sent";
    if (code === "needs_review") return "state-attention";
    if (code === "failed_permanent") return "state-failed";
    return "state-waiting";
  }

  function renderTargets(data) {
    const list = $("target-list");
    $("target-count").textContent = String(data.targets.length);
    if (!data.targets.length) {
      list.innerHTML = '<div class="empty-state">名单里还没有对话。粘贴一个 codex://threads/… 链接或 UUID，开始自动续跑。</div>';
      return;
    }
    list.innerHTML = data.targets.map((target, index) => {
      const delivery = target.latest_delivery;
      let note = "";
      if (delivery) {
        const time = delivery.verified_at || delivery.updated_at;
        note = `<p class="delivery-note">最近投递：<strong>${escapeHtml(delivery.state_label)}</strong>`;
        if (delivery.last_error && ["needs_review", "failed_permanent"].includes(delivery.state)) {
          note += ` · ${escapeHtml(delivery.last_error)}`;
        } else if (time) {
          note += ` · ${escapeHtml(formatTime(time))}`;
        }
        note += "</p>";
      }
      if (target.last_error) {
        note += `<p class="delivery-note">目标读取异常：${escapeHtml(target.last_error)}</p>`;
      }
      return `
        <article class="target-card" data-target="${escapeHtml(target.thread_id)}">
          <div class="target-index">${String(index + 1).padStart(2, "0")}</div>
          <div class="target-main">
            <div class="target-heading">
              <h3>${escapeHtml(target.name)}</h3>
              <span class="status-chip ${targetStatusClass(target.state_code)}">${escapeHtml(target.state_label)}</span>
            </div>
            <div class="uuid-row">
              <code class="uuid-code">${escapeHtml(target.thread_id)}</code>
              <button type="button" class="mini-button" data-action="copy" data-uuid="${escapeHtml(target.thread_id)}">复制</button>
            </div>
            ${target.cwd ? `<p class="target-path">${escapeHtml(target.cwd)}</p>` : ""}
            ${note}
          </div>
          <div class="target-actions">
            <button type="button" class="mini-button" data-action="rename" data-uuid="${escapeHtml(target.thread_id)}">修改任务名</button>
            <button type="button" class="remove-button" data-action="remove" data-uuid="${escapeHtml(target.thread_id)}">移除</button>
          </div>
        </article>`;
    }).join("");
  }

  function renderTimeline(data) {
    const list = $("timeline-list");
    if (!data.events.length) {
      list.innerHTML = '<div class="empty-state">还没有观察到重置。额度耗尽后的第一次计划恢复会出现在这里；普通窗口轮换也会记录，但不会触发发送。</div>';
      return;
    }
    list.innerHTML = data.events.map((event) => {
      const deliveries = (event.deliveries || []).map((delivery) => `${delivery.target_name}：${delivery.state_label}`).join(" ｜ ");
      const outcomeText = deliveries ? event.outcome_label : event.outcome_label;
      const detail = deliveries ? `<p class="event-detail">${escapeHtml(deliveries)}</p>` : "";
      return `
        <article class="event-row">
          <span class="status-chip event-kind ${event.trigger_candidate ? "state-sending" : "state-waiting"}">${escapeHtml(event.kind_label)}</span>
          <div>
            <p class="event-label">服务端计划重置</p>
            <p class="event-time">${escapeHtml(formatTime(event.scheduled_at))}</p>
            <p class="event-detail">${escapeHtml(event.category_label)}</p>
          </div>
          <div>
            <p class="event-label">本机确认重置</p>
            <p class="event-time">${escapeHtml(formatTime(event.confirmed_at))}</p>
            <p class="event-detail">已用额度 ${escapeHtml(event.used_before)}% → ${escapeHtml(event.used_after)}%</p>
          </div>
          <div class="event-outcome">
            <span class="status-chip ${event.trigger_candidate ? "state-sent" : "state-waiting"}">${escapeHtml(outcomeText)}</span>
            ${detail}
          </div>
        </article>`;
    }).join("");
  }

  function render(data) {
    state.data = data;
    renderWatcher(data);
    renderBanner(data);
    renderQuota(data);
    renderTargets(data);
    renderTimeline(data);
    const mobileAccess = $("mobile-access");
    if (data.mobile && data.mobile.enabled && data.mobile.url) {
      mobileAccess.hidden = false;
      mobileAccess.textContent = `手机访问：${data.mobile.url}（仅家庭 Wi‑Fi，需密码）`;
    } else {
      mobileAccess.hidden = true;
      mobileAccess.textContent = "";
    }
    $("footer-updated").textContent = `页面更新 ${formatTime(data.now)}`;
  }

  async function refresh() {
    if (state.refreshTimer) window.clearTimeout(state.refreshTimer);
    try {
      const data = await api("/api/state");
      state.connectionError = "";
      render(data);
    } catch (error) {
      state.connectionError = error.message;
      if (state.data) renderBanner(state.data);
    } finally {
      state.refreshTimer = window.setTimeout(refresh, 3000);
    }
  }

  $("pause-button").addEventListener("click", async () => {
    if (!state.data || state.busy) return;
    state.busy = true;
    renderWatcher(state.data);
    try {
      const targetPaused = !state.data.paused;
      await api("/api/pause", { method: "POST", body: JSON.stringify({ paused: targetPaused }) });
      toast(targetPaused ? "已暂停自动发送；监测与记录继续运行" : "已恢复自动发送");
      await refresh();
    } catch (error) {
      toast(error.message, true);
    } finally {
      state.busy = false;
      if (state.data) renderWatcher(state.data);
    }
  });

  $("logout-button").addEventListener("click", async () => {
    try {
      await api("/api/mobile/logout", { method: "POST", body: "{}" });
    } catch (_error) { /* redirect even if the session had already expired */ }
    window.location.replace("/");
  });

  $("add-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const errorNode = $("add-error");
    errorNode.hidden = true;
    if (state.data && state.data.watcher && state.data.watcher.last_error_code === "CodexNotFoundError") {
      errorNode.textContent = "Codex 尚未就绪，请先安装并登录 Codex；后台会自动重试。";
      errorNode.hidden = false;
      return;
    }
    const thread = $("add-thread").value.trim();
    const name = $("add-name").value.trim();
    if (!thread) {
      errorNode.textContent = "请填写 Codex 对话 UUID 或 codex://threads/… 链接";
      errorNode.hidden = false;
      $("add-thread").focus();
      return;
    }
    const button = $("add-submit");
    button.disabled = true;
    const original = button.innerHTML;
    button.textContent = "正在核对 Codex 对话…";
    try {
      await api("/api/targets", { method: "POST", body: JSON.stringify({ thread, name }) });
      $("add-thread").value = "";
      $("add-name").value = "";
      toast("已加入自动续跑名单");
      await refresh();
    } catch (error) {
      errorNode.textContent = error.message;
      errorNode.hidden = false;
    } finally {
      button.disabled = Boolean(state.data && state.data.watcher && state.data.watcher.last_error_code === "CodexNotFoundError");
      button.innerHTML = original;
    }
  });

  async function copyText(value) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (_error) { /* fall through */ }
    const area = document.createElement("textarea");
    area.value = value;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_error) { ok = false; }
    area.remove();
    return ok;
  }

  $("target-list").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button || !state.data) return;
    const target = state.data.targets.find((item) => item.thread_id === button.dataset.uuid);
    if (!target) return;
    if (button.dataset.action === "copy") {
      toast((await copyText(target.thread_id)) ? "UUID 已复制" : "复制失败，请手动选择 UUID", false);
      return;
    }
    if (button.dataset.action === "rename") {
      const name = window.prompt("设置中文任务名", target.name);
      if (name === null) return;
      const clean = name.trim();
      if (!clean) { toast("任务名不能为空", true); return; }
      try {
        await api(`/api/targets/${encodeURIComponent(target.thread_id)}`, { method: "PATCH", body: JSON.stringify({ name: clean }) });
        toast("任务名已更新");
        await refresh();
      } catch (error) { toast(error.message, true); }
      return;
    }
    if (button.dataset.action === "remove") {
      const confirmed = window.confirm(`从自动续跑名单移除「${target.name}」？\n\n这会停止以后向它自动发送，并保留重置历史。已经进入 Codex 队列的消息不会被撤回。`);
      if (!confirmed) return;
      try {
        await api(`/api/targets/${encodeURIComponent(target.thread_id)}`, { method: "DELETE" });
        toast("已移除，历史记录保留");
        await refresh();
      } catch (error) { toast(error.message, true); }
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
  window.setInterval(updateCountdowns, 1000);
  refresh();
})();
