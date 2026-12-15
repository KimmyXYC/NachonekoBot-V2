"use strict";
const tg = window.Telegram?.WebApp;
const main = document.querySelector("main");
const tabs = document.querySelectorAll("nav button");
const labels = { speech: "发言榜", dragon: "龙王榜", stickers: "贴纸榜" };
const periods = { "1d": "今天", "7d": "近 7 天", "30d": "近 30 天" };
const fmt = (n) => Number(n).toLocaleString("zh-CN");
let mode = "member",
  group = null,
  groups = [],
  uid,
  section,
  period = "1d",
  user,
  page = 0,
  version = 0,
  groupsVersion = 0,
  saving = false;
let partial = false,
  loading = false;
const defaultAvatar =
  '<span class="avatar" aria-hidden="true"><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.5"/><path d="M2 20v-1a7 6 0 0 1 14 0v1M16 5q6 3 0 6m2 3q4 1 4 6"/></svg></span>';
const esc = (value) =>
  String(value).replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
function theme() {
  document.documentElement.classList.toggle("dark", tg?.colorScheme === "dark");
}
theme();
tg?.onEvent("themeChanged", theme);
tg?.ready();
tg?.expand();
tg?.BackButton?.onClick(() => go(mode));
async function api(path, body) {
  const response = await fetch("/api/groups" + path, {
    method: body ? "PATCH" : "GET",
    headers: {
      "X-Telegram-Init-Data": tg.initData,
      "Content-Type": "application/json",
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok)
    throw new Error(
      {
        401: "登录已失效，请从 Telegram 重新打开。",
        403: "权限或功能状态已变更，请返回刷新。",
        429: "操作过于频繁，请稍后重试。",
      }[response.status] || "暂时无法读取群组数据，请稍后重试。",
    );
  return response.json();
}
const empty = (title, detail = "") =>
  '<div class="card empty"><b>' +
  esc(title) +
  "</b><p>" +
  esc(detail) +
  "</p></div>";
const heading = () =>
  '<div class="head"><button data-back aria-label="返回">‹</button><h1>' +
  esc(group.title) +
  "</h1></div>";
function fail(error) {
  main.innerHTML =
    (group ? heading() : "") +
    empty("加载失败", error.message) +
    '<button class="action" data-refresh>重新加载</button>';
}
function showGroups() {
  const list = groups.filter((g) => mode === "member" || g.manage);
  main.innerHTML =
    "<h1>" +
    (mode === "member" ? "我的群组" : "群组管理") +
    "</h1><p>" +
    (mode === "member"
      ? "选择群组，查看活跃度和贴纸排行。"
      : "选择你有权限管理的群组，修改功能和定时任务。") +
    "</p>" +
    list
      .map(
        (g) =>
          '<button class="row group" data-id="' +
          g.id +
          '">' +
          (g.avatar
            ? '<img class="avatar" alt="" decoding="async" src="' +
              esc(g.avatar) +
              '">'
            : defaultAvatar) +
          '<span class="name">' +
          esc(g.title) +
          "<small>" +
          g.id +
          "</small></span>" +
          (g.manage ? '<span class="tag">可管理</span>' : "") +
          '<span class="arrow">›</span></button>',
      )
      .join("") +
    (loading
      ? "<p>正在核验群组身份…</p>"
      : list.length
        ? ""
        : empty(
            mode === "member" ? "没有找到群组" : "没有可管理的群组",
            "请确认机器人已加入群组并具有管理员权限。\n可在群内发送 /app 后刷新。",
          )) +
    (partial ? "<p>部分群组未能核验，请稍后刷新。</p>" : "");
}
async function loadGroups(forceRefresh = false) {
  if (!tg?.initData) {
    main.innerHTML = empty(
      "请在 Telegram 内打开",
      "向机器人发送 /app，点击按钮进入群组中心。",
    );
    return;
  }
  const gv = ++groupsVersion;
  groups = [];
  partial = false;
  loading = true;
  if (!group) showGroups();
  let cursor;
  try {
    do {
      const params = [];
      if (cursor) params.push("offset=" + cursor);
      if (forceRefresh) params.push("refresh=1");
      const result = await api(params.length ? "?" + params.join("&") : "");
      if (gv !== groupsVersion) return;
      uid = result.uid;
      groups.push(...result.groups);
      partial ||= result.partial;
      cursor = result.next;
      loading = !!cursor;
      if (!group) showGroups();
    } while (cursor && gv === groupsVersion);
  } catch (e) {
    if (gv === groupsVersion) {
      loading = false;
      partial = true;
      if (!group) groups.length ? showGroups() : fail(e);
    }
  }
}
function go(next) {
  if (saving) return;
  mode = next;
  group = null;
  version++;
  tg?.BackButton?.hide();
  tabs.forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.mode === mode)),
  );
  window.scrollTo(0, 0);
  if (!loading && (!groups.length || partial)) loadGroups(false);
  else showGroups();
}
const options = (values, selected) =>
  Object.entries(values)
    .map(
      ([key, name]) =>
        '<option value="' +
        esc(key) +
        '" ' +
        (String(selected) === key ? "selected" : "") +
        ">" +
        esc(name) +
        "</option>",
    )
    .join("");
function settings(s) {
  const select = (name, kind, values, value) =>
    '<label class="row"><span class="name">' +
    name +
    '</span><select data-kind="' +
    kind +
    '">' +
    options(values, value) +
    "</select></label>";
  const switches = (title, kind, items) =>
    items.length
      ? "<h2>" +
        title +
        '</h2><div class="card">' +
        items
          .map(
            (i) =>
              '<label class="row"><span class="name">' +
              esc(i.label) +
              (i.description ? "<small>" + esc(i.description) + "</small>" : "") +
              '</span><input type="checkbox" role="switch" data-kind="' +
              kind +
              '" data-key="' +
              esc(i.key) +
              '" ' +
              (i.value ? "checked" : "") +
              "></label>",
          )
          .join("") +
        "</div>"
      : "";
  const hours = Array.from(
    { length: 24 },
    (_, i) => String(i).padStart(2, "0") + ":00",
  );
  main.innerHTML =
    heading() +
    '<p>修改后立即保存，同步至群内设置。</p><div class="card">' +
    select("群组语言", "language", s.languages, s.language) +
    (s.cutoff != null
      ? select("统计日分界 · 北京时间", "cutoff", hours, s.cutoff)
      : "") +
    "</div>" +
    switches("插件开关", "plugin", s.plugins) +
    switches("定时任务", "job", s.jobs);
}
function buttons(items, current, attr) {
  return (
    '<div class="tabs">' +
    items
      .map(
        ([key, text]) =>
          "<button data-" +
          attr +
          '="' +
          key +
          '" aria-pressed="' +
          (current === key) +
          '">' +
          text +
          "</button>",
      )
      .join("") +
    "</div>"
  );
}
function leaderboard(data) {
  const dragon = section === "dragon";
  const rows = data.rows
    .map((r, i) => {
      const score = dragon ? r.total_wins : r.total;
      const pct =
        (100 * score) / (dragon ? data.rows[0].total_wins : data.rows[0].total);
      return (
        '<div class="row"><span class="rank">' +
        (i + 1) +
        '</span><div class="name">' +
        esc(r.display_name) +
        (r.user_id === uid ? " · 我" : "") +
        (dragon ? "<small>最长连任 " + r.max_streak + " 天</small>" : "") +
        '<div class="bar"><i style="width:' +
        pct +
        '%"></i></div></div><b>' +
        fmt(score) +
        (dragon ? " 天" : " 条") +
        "</b></div>"
      );
    })
    .join("");
  return (
    '<div class="summary"><span><small>' +
    (dragon ? "累计结算天数" : "全群发言总数") +
    "</small><b>" +
    fmt(data.total) +
    "</b></span><span>" +
    (dragon
      ? "历届龙王"
      : periods[period] + "<small>北京时间每日 " + data.cutoff + ":00 分界</small>") +
    "</span></div>" +
    (rows
      ? '<div class="card">' + rows + "</div><p>最多展示前 100 名</p>"
      : empty(
          "暂无记录",
          dragon ? "每天结算上一统计日的发言，无人发言时不产生龙王。" : "该时段还没有发言记录。",
        ))
  );
}
function stickers(data, users) {
  const opts = users
    .filter((u) => u.user_id !== uid)
    .map(
      (u) =>
        '<option value="' +
        u.user_id +
        '" ' +
        (u.user_id === user ? "selected" : "") +
        ">" +
        esc(u.name || "用户") +
        " · " +
        u.user_id +
        "</option>",
    )
    .join("");
  const picker =
    '<select class="picker" aria-label="选择群员" id="person"><option value="' +
    uid +
    '">我的贴纸</option>' +
    opts +
    "</select>";
  if (!data.rows.length)
    return (
      picker + empty("暂无贴纸记录", "仅统计功能开启后发送的 Telegram 贴纸。")
    );
  const cards = data.rows
    .map((r, i) => {
      const emoji = r.emoji || "🐾";
      const media = !r.src
        ? '<span class="emoji">' + esc(emoji) + "</span>"
        : r.kind === "video" || r.src.startsWith("data:video")
          ? '<video class="pending" muted autoplay loop playsinline data-emoji="' +
            esc(emoji) +
            '" src="' +
            esc(r.src) +
            '"></video>'
          : '<img class="pending" alt="贴纸" decoding="async" data-emoji="' +
            esc(emoji) +
            '"' +
            (r.kind ? ' data-kind="' + esc(r.kind) + '"' : "") +
            ' src="' +
            esc(r.src) +
            '">';
      return (
        '<div class="tile"><span class="rank">' +
        (page * 12 + i + 1) +
        "</span>" +
        media +
        "<b>" +
        fmt(r.count) +
        " 次</b></div>"
      );
    })
    .join("");
  const pages = Math.ceil(data.distinct / 12);
  return (
    picker +
    '<div class="summary"><span><small>累计发送</small><b>' +
    fmt(data.total) +
    "</b></span><span>" +
    fmt(data.distinct) +
    ' 种贴纸</span></div><div class="grid">' +
    cards +
    "</div>" +
    (pages > 1
      ? '<div class="pages"><button data-page="-1" ' +
        (!page ? "disabled" : "") +
        ">上一页</button>" +
        (page + 1) +
        " / " +
        pages +
        '<button data-page="1" ' +
        (page + 1 >= pages ? "disabled" : "") +
        ">下一页</button></div>"
      : "")
  );
}
function emojiFallback(el) {
  const span = document.createElement("span");
  span.className = "emoji";
  span.textContent = el.dataset.emoji || "🐾";
  el.replaceWith(span);
}
main.addEventListener(
  "load",
  (e) => {
    if (e.target.matches?.(".tile img")) e.target.classList.remove("pending");
  },
  true,
);
main.addEventListener(
  "loadeddata",
  (e) => {
    if (e.target.matches?.(".tile video")) e.target.classList.remove("pending");
  },
  true,
);
main.addEventListener(
  "error",
  (e) => {
    const el = e.target;
    if (!el.isConnected) return;
    if (el.matches?.(".group img.avatar")) {
      el.outerHTML = defaultAvatar;
      return;
    }
    if (!el.matches?.(".tile img, .tile video")) return;
    if (
      el.tagName === "IMG" &&
      el.dataset.kind !== "image" &&
      el.getAttribute("src")?.startsWith("/api/media/")
    ) {
      const video = document.createElement("video");
      video.className = "pending";
      video.muted = true;
      video.autoplay = true;
      video.loop = true;
      video.playsInline = true;
      video.dataset.emoji = el.dataset.emoji || "🐾";
      video.src = el.getAttribute("src");
      el.replaceWith(video);
      return;
    }
    emojiFallback(el);
  },
  true,
);
async function detail(refresh = false) {
  const v = ++version;
  tg?.BackButton?.show();
  window.scrollTo(0, 0);
  const base = "/" + group.id + "/";
  main.innerHTML = heading() + "<p>加载中…</p>";
  try {
    if (mode === "manage") {
      const s = await api(base + "settings");
      if (v === version) settings(s);
      return;
    }
    if (refresh || !group.boards) {
      const info = await api(base + "overview");
      if (v !== version) return;
      Object.assign(group, info);
      if (refresh) group.stickerUsers = null;
    }
    const available = Object.entries(labels).filter(([key]) =>
      group.boards.includes(key),
    );
    if (!available.length) {
      main.innerHTML =
        heading() +
        empty(
          "统计未开启",
          "请在「管理」中开启发言统计，或开启表情包使用统计。",
        );
      return;
    }
    if (!available.some(([k]) => k === section)) section = available[0][0];
    const top =
      heading() +
      buttons(available, section, "section") +
      (section === "speech"
        ? buttons(Object.entries(periods), period, "period")
        : "");
    main.innerHTML = top + "<p>正在读取排行榜…</p>";
    const needUsers = section === "stickers" && !group.stickerUsers;
    const result = await api(
      base +
        section +
        (section === "stickers"
          ? "?user=" + user + "&page=" + page + (needUsers ? "" : "&users=0")
          : "?period=" + period),
    );
    if (v === version) {
      if (section === "stickers" && Array.isArray(result.users))
        group.stickerUsers = result.users;
      main.innerHTML =
        top +
        (section === "stickers"
          ? stickers(result, group.stickerUsers || [])
          : leaderboard(result));
      if (section === "stickers")
        main.querySelectorAll(".tile img.pending").forEach((img) => {
          if (img.complete && img.naturalWidth > 0)
            img.classList.remove("pending");
        });
    }
  } catch (e) {
    if (v === version) fail(e);
  }
}
function refresh() {
  if (!saving) group ? detail(true) : loadGroups(true);
}
document.querySelector("#refresh").onclick = refresh;
tabs.forEach((btn) => (btn.onclick = () => go(btn.dataset.mode)));
main.onclick = (e) => {
  const b = e.target.closest("button");
  if (!b || saving) return;
  const d = b.dataset;
  if ("back" in d) return go(mode);
  if ("refresh" in d) return refresh();
  if (d.id) {
    group = groups.find((g) => g.id === Number(d.id));
    section = null;
    page = 0;
    user = uid;
    period = "1d";
    return detail(true);
  }
  if (d.period) period = d.period;
  if (d.section) section = d.section;
  if (d.page) page += Number(d.page);
  detail();
};
main.onchange = async (e) => {
  const el = e.target;
  if (el.id === "person") {
    user = Number(el.value);
    page = 0;
    return detail();
  }
  const { kind, key = "" } = el.dataset;
  const value =
    el.type === "checkbox"
      ? el.checked
      : kind === "cutoff"
        ? Number(el.value)
        : el.value;
  saving = true;
  main.querySelectorAll("input,select").forEach((i) => (i.disabled = true));
  try {
    const result = await api("/" + group.id + "/settings", {
      kind,
      key,
      value,
    });
    settings(result);
    const notice = document.createElement("div");
    notice.id = "notice";
    notice.textContent = "已保存";
    main.append(notice);
    setTimeout(() => notice.remove(), 1400);
  } catch (e) {
    fail(e);
  } finally {
    saving = false;
  }
};
loadGroups();
