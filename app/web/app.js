// 프론트 흐름: 피드(더미) → 채팅 → 검색 완료 시 피드 갱신.
// 서버: /ws/chat(진행 이벤트 스트림, 실패 시 /api/chat), /api/reset, /api/feedback

// crypto.randomUUID()는 HTTPS·localhost(보안 컨텍스트)에서만 있다.
// http://IP로 접속하면 undefined라 스크립트 전체가 멈추므로, getRandomValues로 대체한다.
function uuid() {
  if (window.crypto && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;  // version 4
  b[8] = (b[8] & 0x3f) | 0x80;  // variant
  const h = [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

const SESSION_ID = uuid();

// 재방문 측정용 브라우저 식별자. 개인정보 없이 무작위 값만 저장한다.
const VISITOR_ID = (() => {
  try {
    let v = localStorage.getItem("wh_visitor");
    if (!v) { v = uuid(); localStorage.setItem("wh_visitor", v); }
    return v;
  } catch (_) { return ""; }
})();

// 처음 온 사람이 무엇을 물어볼지 알 수 있게 보여주는 예시 질문
const EXAMPLES = [
  "이번 주말 성수동에서 친구랑 갈 맛집",
  "부모님 모시고 갈 분당 한정식",
  "비 오는 날 혼자 가기 좋은 연남동 카페",
  "다음 달 서울 근교 축제",
];

const DOMAIN = {
  restaurant: { label: "맛집", cls: "domain-restaurant" },
  cafe:       { label: "카페", cls: "domain-cafe" },
  festival:   { label: "축제", cls: "domain-festival" },
  spot:       { label: "명소", cls: "domain-spot" },
};

const el = {
  feed:      document.getElementById("feed"),
  feedSub:   document.getElementById("feed-sub"),
  chatView:  document.getElementById("chat-view"),
  messages:  document.getElementById("messages"),
  composer:  document.getElementById("composer"),
  input:     document.getElementById("chat-input"),
  send:      document.querySelector(".send-btn"),
};

// ── 피드 렌더 ────────────────────────────────────────
function renderPlaceholderFeed() {
  const domains = Object.values(DOMAIN);
  el.feed.innerHTML = "";
  for (let i = 0; i < 10; i++) {
    const d = domains[i % domains.length];
    el.feed.insertAdjacentHTML("beforeend", `
      <article class="card is-placeholder">
        <div class="card-media ${d.cls}"><span class="badge">준비 중</span></div>
        <div class="card-body">
          <span class="ghost"></span>
          <span class="ghost short"></span>
        </div>
      </article>`);
  }
}

function renderFeed(cards, turn) {
  el.feed.innerHTML = "";
  cards.forEach((c) => el.feed.insertAdjacentHTML("beforeend", cardHtml(c, turn)));
  el.feed.scrollTop = 0;
}

function cardHtml(c, turn) {
  const d = DOMAIN[c.domain] || { label: c.domain, cls: "" };
  const meta = cardMeta(c);
  const chips = (c.highlights || [])
    .map((h) => `<span class="chip">${esc(h)}</span>`)
    .join("");
  const src = c.source
    ? `<a class="card-src" href="${esc(c.source)}" target="_blank" rel="noopener">지도에서 보기 ↗</a>`
    : "";
  return `
    <article class="card">
      <div class="card-media ${d.cls}"><span class="badge">${esc(d.label)}</span></div>
      <div class="card-body">
        <h3 class="card-name">${esc(c.name)}</h3>
        ${meta ? `<div class="card-meta">${meta}</div>` : ""}
        <p class="card-reason">${esc(c.reason)}</p>
        ${chips ? `<div class="card-chips">${chips}</div>` : ""}
        ${src}
        <div class="card-fb" data-turn="${turn}" data-place="${esc(c.name)}">
          <button type="button" class="fb-btn" data-v="1" aria-label="좋아요">👍</button>
          <button type="button" class="fb-btn" data-v="-1" aria-label="별로예요">👎</button>
        </div>
      </div>
    </article>`;
}

function cardMeta(c) {
  const parts = [];
  if (c.address) parts.push(`📍 ${esc(c.address)}`);
  if (c.period)  parts.push(`📅 ${esc(c.period)}`);
  if (c.caution) parts.push(`⚠️ ${esc(c.caution)}`);
  return parts.join(" · ");
}

// ── 채팅 렌더 ────────────────────────────────────────
function addBubble(text, who) {
  const b = document.createElement("div");
  b.className = `bubble ${who}`;
  b.textContent = text;
  el.messages.appendChild(b);
  el.messages.scrollTop = el.messages.scrollHeight;
  return b;
}

function showTyping() {
  const b = document.createElement("div");
  b.className = "bubble bot typing";
  b.innerHTML = `<span class="dot"></span><span class="dot"></span><span class="dot"></span>
                 <span class="typing-text">질문을 이해하고 있어요</span>
                 <span class="typing-sec"></span>`;
  el.messages.appendChild(b);
  el.messages.scrollTop = el.messages.scrollHeight;
  // 검색이 수십 초 걸리므로 경과 시간을 보여줘 멈춘 게 아님을 알린다
  const t0 = Date.now();
  const timer = setInterval(() => {
    b.querySelector(".typing-sec").textContent = `${Math.round((Date.now() - t0) / 1000)}초`;
  }, 1000);
  b.setStatus = (text) => { b.querySelector(".typing-text").textContent = text; };
  b.done = () => { clearInterval(timer); b.remove(); };
  return b;
}

function showExamples() {
  const box = document.createElement("div");
  box.className = "examples";
  box.innerHTML = EXAMPLES.map((q) => `<button type="button" class="example">${esc(q)}</button>`).join("");
  box.addEventListener("click", (e) => {
    const btn = e.target.closest(".example");
    if (!btn || el.input.disabled) return;
    box.remove();
    sendMessage(btn.textContent);
  });
  el.messages.appendChild(box);
}

// ── 뷰 전환 ─────────────────────────────────────────
function openChat() {
  el.chatView.classList.add("is-active");
  if (!el.messages.dataset.greeted) {
    addBubble("어디로, 언제, 누구랑 갈지 편하게 말해주세요. 조건이 모이면 딱 맞는 곳을 찾아드려요!", "bot");
    showExamples();
    el.messages.dataset.greeted = "1";
  }
  el.input.focus();
}

function closeChat() {
  el.chatView.classList.remove("is-active");
}

async function resetChat() {
  await fetch("/api/reset", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: SESSION_ID }),
  });
  el.messages.innerHTML = "";
  delete el.messages.dataset.greeted;
  openChat();
}

// ── 한 턴: 메시지 전송 ───────────────────────────────
// 웹소켓으로 보내 진행 이벤트를 받고, 연결이 안 되면 HTTP로 한 번에 받는다.
let ws = null;

function openSocket() {
  return new Promise((resolve, reject) => {
    if (ws && ws.readyState === WebSocket.OPEN) return resolve(ws);
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const sock = new WebSocket(`${proto}://${location.host}/ws/chat`);
    const timer = setTimeout(() => { sock.close(); reject(new Error("ws timeout")); }, 5000);
    sock.onopen = () => { clearTimeout(timer); ws = sock; resolve(sock); };
    sock.onerror = () => { clearTimeout(timer); reject(new Error("ws error")); };
    sock.onclose = () => { if (ws === sock) ws = null; };
  });
}

function askViaSocket(text, typing) {
  return openSocket().then((sock) => new Promise((resolve, reject) => {
    sock.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "status") typing.setStatus(msg.text);
      else if (msg.type === "result") resolve(msg);
    };
    sock.onclose = () => { ws = null; reject(new Error("연결이 끊겼어요")); };
    sock.send(JSON.stringify({ session_id: SESSION_ID, visitor_id: VISITOR_ID, message: text }));
  }));
}

async function askViaHttp(text) {
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: SESSION_ID, visitor_id: VISITOR_ID, message: text }),
  });
  if (!res.ok) throw new Error(`서버 오류 (${res.status})`);
  return res.json();
}

async function sendMessage(text) {
  addBubble(text, "me");
  setBusy(true);
  const typing = showTyping();

  try {
    let data;
    try {
      data = await askViaSocket(text, typing);
    } catch (wsErr) {
      // 웹소켓을 못 열었을 때만 HTTP로 다시 보낸다(보낸 뒤 끊긴 경우는 중복 실행이 되므로 제외)
      if (!String(wsErr.message).startsWith("ws ")) throw wsErr;
      data = await askViaHttp(text);
    }
    typing.done();

    if (String(data.kind || "").startsWith("blocked:invite")) showInvite();

    if (data.feed) {
      addBubble(data.reply, "bot");
      renderFeed(data.feed, data.turn);
      el.feedSub.textContent = "추천 결과예요";
      setTimeout(closeChat, 600);   // 봇 답변 잠깐 보여주고 피드로 전환
    } else {
      addBubble(data.reply, "bot");
    }
  } catch (err) {
    typing.done();
    addBubble(`앗, 문제가 생겼어요: ${err.message}\n잠시 후 다시 시도해 주세요.`, "bot");
  } finally {
    setBusy(false);
  }
}

function feedSubText(slots) {
  const bits = [slots.region, slots.companion, slots.purpose].filter(Boolean);
  return bits.length ? `${bits.join(" · ")} 추천이에요` : "추천 결과예요";
}

function setBusy(busy) {
  el.input.disabled = busy;
  el.send.disabled = busy;
  if (!busy) el.input.focus();
}

// ── 유틸 ────────────────────────────────────────────
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (m) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[m]));
}

// ── 피드백 ──────────────────────────────────────────
el.feed.addEventListener("click", async (e) => {
  const btn = e.target.closest(".fb-btn");
  if (!btn) return;
  const box = btn.parentElement;
  if (box.dataset.sent) return;
  box.dataset.sent = "1";
  box.querySelectorAll(".fb-btn").forEach((b) => b.classList.toggle("is-on", b === btn));
  try {
    await fetch("/api/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: SESSION_ID,
        visitor_id: VISITOR_ID,
        turn: Number(box.dataset.turn),
        place: box.dataset.place,
        value: Number(btn.dataset.v),
      }),
    });
  } catch (_) { /* 피드백 실패는 사용 흐름을 막지 않는다 */ }
});

// ── 바인딩 ──────────────────────────────────────────
document.getElementById("open-chat").addEventListener("click", openChat);
document.getElementById("close-chat").addEventListener("click", closeChat);
document.getElementById("reset-chat").addEventListener("click", resetChat);
el.composer.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = el.input.value.trim();
  if (!text || el.input.disabled) return;
  el.input.value = "";
  sendMessage(text);
});

// ── 암묵 피드백: 지도 링크 클릭 ─────────────────────
el.feed.addEventListener("click", (e) => {
  const a = e.target.closest(".card-src");
  if (!a) return;
  const box = a.parentElement.querySelector(".card-fb");
  const body = JSON.stringify({
    session_id: SESSION_ID, visitor_id: VISITOR_ID, type: "place_click",
    turn: Number(box?.dataset.turn || 0), place: box?.dataset.place || "",
  });
  // 새 탭으로 넘어가도 기록이 남도록 sendBeacon을 우선 쓴다
  const blob = new Blob([body], { type: "application/json" });
  if (!(navigator.sendBeacon && navigator.sendBeacon("/api/event", blob))) {
    fetch("/api/event", { method: "POST", headers: { "Content-Type": "application/json" }, body, keepalive: true });
  }
});

// ── 비공개 베타 초대 코드 ─────────────────────────────
const inviteEl = document.getElementById("invite");
function showInvite() { inviteEl.hidden = false; document.getElementById("invite-code").focus(); }
document.getElementById("invite-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const code = document.getElementById("invite-code").value.trim();
  const res = await fetch("/api/invite", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code }),
  });
  if (res.ok) {
    inviteEl.hidden = true;
    if (ws) { ws.close(); ws = null; }  // 쿠키를 새로 실어 다시 연결
  } else {
    document.getElementById("invite-err").textContent = "코드가 맞지 않아요. 다시 확인해 주세요.";
  }
});
fetch("/api/invite").then((r) => r.json()).then((s) => { if (s.required && !s.ok) showInvite(); }).catch(() => {});

renderPlaceholderFeed();
