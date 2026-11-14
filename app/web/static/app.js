// Локальное время вместо UTC в ISO
function formatTimes(root) {
  (root || document).querySelectorAll("time[datetime]").forEach(function (el) {
    var d = new Date(el.getAttribute("datetime"));
    if (!isNaN(d)) el.textContent = d.toLocaleString("ru-RU", {dateStyle: "short", timeStyle: "short"});
  });
}
formatTimes();

// Ctrl/Cmd+Enter отправляет ответ
document.addEventListener("keydown", function (e) {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.tagName === "TEXTAREA") {
    e.target.form.requestSubmit();
  }
});

// Подгрузка новых сообщений в открытой заявке
function watchChat(chat) {
  if (!chat) return;
  chat.scrollTop = chat.scrollHeight;
  var ticketId = chat.dataset.ticket;
  setInterval(function () {
    fetch("/api/tickets/" + ticketId + "/messages?after=" + chat.dataset.lastId)
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !data.messages.length) return;
        data.messages.forEach(function (m) {
          var wrap = document.createElement("div");
          wrap.className = "msg msg-" + m.direction;
          var bubble = document.createElement("div");
          bubble.className = "bubble";
          bubble.textContent = m.text;
          var meta = document.createElement("div");
          meta.className = "meta";
          var time = document.createElement("time");
          time.setAttribute("datetime", m.created_at);
          meta.append((m.direction === "out" ? (m.author_name || m.author) : "клиент") + " · ", time);
          wrap.append(bubble, meta);
          chat.append(wrap);
          chat.dataset.lastId = m.id;
        });
        formatTimes(chat);
        chat.scrollTop = chat.scrollHeight;
      })
      .catch(function () {});
  }, 3000);
}

// На странице списка — перезагрузка, если появились новые сообщения
function watchUnread() {
  var last = null;
  setInterval(function () {
    fetch("/api/tickets/unread")
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        var key = data.unread + ":" + data.open;
        if (last !== null && key !== last) location.reload();
        last = key;
      })
      .catch(function () {});
  }, 5000);
}

// Сгруппированная столбчатая диаграмма «Поступило / Разобрано» (SVG, без библиотек)
function renderBarChart(el, data) {
  if (!el) return;
  var SERIES = [
    {key: "received", name: "Поступило", cls: "s1"},
    {key: "closed", name: "Разобрано", cls: "s2"}
  ];
  var NS = "http://www.w3.org/2000/svg";
  var tip = document.createElement("div");
  tip.className = "chart-tip";
  tip.hidden = true;

  function svg(tag, attrs) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }

  // Верх шкалы = 4 целых «круглых» шага, минимально покрывающих максимум
  function niceMax(v) {
    if (v <= 4) return 4;
    var raw = v / 4, p = Math.pow(10, Math.floor(Math.log10(raw)));
    var steps = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
    for (var i = 0; i < steps.length; i++) {
      var step = steps[i] * p;
      if (step >= 1 && step * 4 >= v && (step % 1 === 0)) return step * 4;
    }
    return Math.ceil(raw) * 4;
  }

  // Столбец со скруглённым (4px) верхом, прижатый к оси
  function barPath(x, y, w, h) {
    var r = Math.min(4, w / 2, h);
    return "M" + x + "," + (y + h) + "V" + (y + r) + "Q" + x + "," + y + " " + (x + r) + "," + y +
      "H" + (x + w - r) + "Q" + (x + w) + "," + y + " " + (x + w) + "," + (y + r) + "V" + (y + h) + "Z";
  }

  function draw() {
    el.innerHTML = "";
    var W = el.clientWidth, H = 240;
    var m = {top: 12, right: 8, bottom: 26, left: 32};
    var iw = W - m.left - m.right, ih = H - m.top - m.bottom;
    var buckets = data.buckets, n = buckets.length;
    var maxV = 0;
    buckets.forEach(function (b) { maxV = Math.max(maxV, b.received, b.closed); });
    var yMax = niceMax(maxV);
    var root = svg("svg", {width: W, height: H, viewBox: "0 0 " + W + " " + H});

    // Сетка и подписи оси Y
    for (var i = 0; i <= 4; i++) {
      var v = yMax * i / 4, y = m.top + ih - ih * i / 4;
      root.append(svg("line", {x1: m.left, x2: W - m.right, y1: y, y2: y, class: i ? "grid" : "axis"}));
      var t = svg("text", {x: m.left - 6, y: y + 4, class: "tick", "text-anchor": "end"});
      t.textContent = v % 1 ? v.toFixed(1) : v;
      root.append(t);
    }

    var band = iw / n, gap = 2;
    var barW = Math.max(2, Math.min(18, (band * 0.7 - gap) / 2));
    var labelEvery = Math.ceil(n / Math.max(1, Math.floor(iw / 56)));

    buckets.forEach(function (b, idx) {
      var cx = m.left + band * idx + band / 2;
      var x0 = cx - barW - gap / 2;
      SERIES.forEach(function (s, si) {
        var h = ih * b[s.key] / yMax;
        if (h > 0) root.append(svg("path", {d: barPath(x0 + si * (barW + gap), m.top + ih - h, barW, h), class: "bar " + s.cls}));
      });
      if (idx % labelEvery === 0 || idx === n - 1 && n <= 8) {
        var lt = svg("text", {x: cx, y: H - 8, class: "tick", "text-anchor": "middle"});
        lt.textContent = b.label;
        root.append(lt);
      }
      // Зона наведения шире самих столбцов
      var hit = svg("rect", {x: m.left + band * idx, y: m.top, width: band, height: ih, class: "hit"});
      hit.addEventListener("mouseenter", function () { show(idx, cx); });
      hit.addEventListener("mouseleave", function () { tip.hidden = true; hl.setAttribute("opacity", 0); });
      root.append(hit);
    });

    var hl = svg("rect", {x: 0, y: m.top, width: band, height: ih, class: "hover-band", opacity: 0});
    root.insertBefore(hl, root.firstChild);

    function show(idx, cx) {
      var b = buckets[idx];
      hl.setAttribute("x", m.left + band * idx);
      hl.setAttribute("opacity", 1);
      tip.innerHTML = "";
      var head = document.createElement("div");
      head.className = "tip-head";
      head.textContent = (data.kind === "week" ? "Неделя с " : "") + b.label;
      tip.append(head);
      SERIES.forEach(function (s) {
        var row = document.createElement("div");
        row.className = "tip-row";
        var sw = document.createElement("i");
        sw.className = "swatch " + s.cls;
        var name = document.createElement("span");
        name.textContent = s.name;
        var val = document.createElement("b");
        val.textContent = b[s.key];
        row.append(sw, name, val);
        tip.append(row);
      });
      tip.hidden = false;
      var left = Math.min(Math.max(cx - tip.offsetWidth / 2, 0), W - tip.offsetWidth);
      tip.style.left = left + "px";
      tip.style.top = "0px";
    }

    el.append(root, tip);
  }

  draw();
  if (window.ResizeObserver) {
    var lastW = el.clientWidth;
    new ResizeObserver(function () {
      if (el.clientWidth !== lastW) { lastW = el.clientWidth; draw(); }
    }).observe(el);
  }
}

// Подтверждение опасных действий: <form data-confirm="Текст вопроса">
document.addEventListener("submit", function (e) {
  var text = e.target.getAttribute && e.target.getAttribute("data-confirm");
  if (text && !window.confirm(text)) e.preventDefault();
});

// Кнопка «Скопировать»: <button data-copy="id-элемента-с-текстом">
document.addEventListener("click", function (e) {
  var btn = e.target.closest && e.target.closest("[data-copy]");
  if (!btn) return;
  var src = document.getElementById(btn.getAttribute("data-copy"));
  var text = src.value !== undefined ? src.value : src.textContent;
  var label = btn.textContent;
  function done() {
    btn.textContent = "Скопировано ✓";
    setTimeout(function () { btn.textContent = label; }, 2000);
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done, fallback);
  } else {
    fallback();
  }
  function fallback() {
    src.classList.remove("visually-hidden");
    src.select();
    try { document.execCommand("copy"); done(); } catch (err) { /* текст выделен — можно скопировать вручную */ }
  }
});

// Закрывать выпадающее меню действий по клику вне него
document.addEventListener("click", function (e) {
  document.querySelectorAll("details.menu[open]").forEach(function (d) {
    if (!d.contains(e.target)) d.removeAttribute("open");
  });
});
