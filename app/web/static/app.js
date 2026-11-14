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
          meta.append((m.direction === "out" ? m.author : "клиент") + " · ", time);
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
