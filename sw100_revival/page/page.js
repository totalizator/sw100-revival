"use strict";
const $ = (id) => document.getElementById(id);
let state = null, editing = false, drawn = "", known = "", offered = "", busyUntil = {}, waiting = {}, polling = 0, asking = false;

// ---------- talking to the program ----------
async function call(method, what, body) {
  const options = { method, headers: { "X-SW100": "1", "Content-Type": "application/json" } };
  if (body) options.body = JSON.stringify(body);
  const stop = new AbortController(), timer = setTimeout(() => stop.abort(), method === "GET" ? 4000 : 20000);
  let answer, data;
  try {
    answer = await fetch("/api/" + what, { ...options, signal: stop.signal }); // without a limit, a machine that is off is noticed only after minutes
    data = await answer.json();
  } catch {
    throw new Error("The program does not answer. Is it still running?");
  } finally {
    clearTimeout(timer);
  }
  if (!answer.ok) throw new Error(sentence(data.error || "This did not work"));
  return data;
}
async function send(what, body = {}, method = "POST") {
  polling++; // an answer that is on its way is older than this command
  try {
    show(await call(method, what, body));
    say("");
    return true;
  } catch (e) {
    say(e.message);
    return false;
  }
}
async function poll() {
  if (!document.hidden && !asking) { // one question at a time, or a slow failure would never count
    const mine = ++polling;
    asking = true;
    try {
      const data = await call("GET", "state");
      if (mine === polling) { show(data); if (lost) say(""); lost = false; }
    } catch (e) {
      if (mine !== polling) return;
      lost = true;
      say(e.message);
      put("connection", "No answer"); // what the page shows is old now: no green, no moving waves
      $("connection").dataset.state = "lost";
      $("player").dataset.playing = "stopped";
      put("toggle", "Play");
      light("wrong");
    } finally {
      asking = false;
    }
  }
}
let lost = false;
const hint = $("result").textContent;
function say(text) { $("message").textContent = text; $("message").hidden = !text; }
function sentence(t) { return t ? t[0].toUpperCase() + t.slice(1) + (/[.?!]$/.test(t) ? "" : ".") : ""; }

// ---------- showing the state ----------
const clock = (s) => (s = Math.floor(s), (s >= 3600 ? Math.floor(s / 3600) + ":" : "") + String(Math.floor(s / 60) % 60).padStart(s >= 3600 ? 2 : 1, "0") + ":" + String(s % 60).padStart(2, "0"));
const mine = (id) => Date.now() < (busyUntil[id] || 0); // the user is moving this slider
function connection(c) {
  if (c.state === "ready") return "Ready";
  if (c.state === "connecting") return c.reason ? "Trying to reach the adapter. " + sentence(c.reason) : `Getting ready, ${c.seconds} of about 20 seconds`;
  if (c.state === "in use") return "Another program is using the adapter. Stop it there, and it continues here by itself.";
  if (c.state === "lost") return "No connection to the adapter: " + sentence(c.reason);
  return "Not connected. It connects when you press Play.";
}
function put(id, text) { if ($(id).textContent !== text) $(id).textContent = text; } // unchanged text stays untouched
function title(text) {
  if ($("title").textContent === text) return;
  $("title").replaceChildren(make("span", text)); // a new element, so that CSS can fade it in
  $("player").style.setProperty("--fit", Math.sqrt(.6 / text.length)); // CSS computes the size from this and the longest word
  $("player").style.setProperty("--from", (text.length * 37) % 100 + "%"); // a different pattern for every title
  $("player").style.setProperty("--word", Math.max(...text.split(/[\s-]+/).map((w) => w.length)));
}
function light(now, mode) {
  const page = document.documentElement, bar = document.querySelector("meta[name=theme-color]");
  page.dataset.light = now;
  if (mode) page.dataset.mode = mode;
  const colour = getComputedStyle(page).getPropertyValue("--light").trim(); // so the address bar follows page.css
  if (bar.content !== colour) bar.content = colour;
}
function show(s) {
  state = s;
  document.title = (s.playing === "playing" && s.title ? s.title + " – " : "") + s.name;
  put("name", s.name);
  put("connection", connection(s.connection));
  $("connection").dataset.state = s.connection.state;
  $("player").style.setProperty("--wait", s.connection.state === "connecting" && !s.connection.reason ? Math.min(s.connection.seconds / 20, 1) : 0);
  title(s.title || "Nothing playing");
  put("subtitle", s.problem ? sentence(s.problem) : s.playing === "starting" ? "Starting…" : s.subtitle);
  const on = s.playing === "playing" || s.playing === "starting";
  put("toggle", on ? "Pause" : "Play");
  $("player").dataset.playing = s.playing;
  const wrong = s.problem || s.connection.state === "lost" || s.connection.state === "in use";
  light(wrong ? "wrong" : s.playing === "playing" ? "on" : "off", s.mode);
  $("seekbar").hidden = !s.duration;
  if (s.duration && !mine("position")) {
    $("position").max = s.duration;
    $("position").value = s.position;
    put("time", clock(s.position) + " / " + clock(s.duration));
  }
  if (!mine("volume")) {
    $("volume").value = s.volume ?? 0;
    put("percent", s.volume === null ? "" : s.volume + "%");
  }
  $("volume").disabled = $("mute").disabled = s.volume === null;
  $("mute").setAttribute("aria-pressed", s.mute);
  $("stations").hidden = s.mode !== "standalone";
  offer(s);
  if (s.stations && !(editing && document.activeElement.matches("#list input"))) stations(); // not while someone is typing
  if (s.stations && !editing) {
    [...$("list").children].forEach((row, i) => row.firstChild.setAttribute("aria-current", s.stations[i].url === s.url));
  }
  info(s);
}
function info(s) {
  const a = s.adapter, all = (a.packets_received || 0) + (a.packets_lost || 0);
  const rows = [
    ["Name", a.name], ["Model", a.model], ["Firmware", a.firmware], ["Address", a.address],
    ["Wi-Fi signal", a.signal == null ? null : a.signal + "%"],
    ["Sound packets lost", all ? `${a.packets_lost} of ${all}` : null],
    ["Music from", s.mode === "lyrion" ? "Lyrion Music Server" : "This page and DLNA apps"],
    ["Program version", s.version],
  ].filter(([, v]) => v != null && v !== "");
  if (known === (known = JSON.stringify(rows))) return;
  $("info").replaceChildren(...rows.flatMap(([k, v]) => [make("dt", k), make("dd", v)]));
}
function make(tag, text, set = {}) {
  const e = Object.assign(document.createElement(tag), set);
  if (text != null) e.textContent = text; // never as HTML: names come from outside
  return e;
}
function labelled(e, text) { e.setAttribute("aria-label", text); return e; }

// ---------- stations ----------
function offer(s) { // what is playing can be saved, if it isn't yet
  const can = s.mode === "standalone" && !!s.url && !s.duration && !s.problem && s.playing !== "stopped" && !s.stations.some((x) => x.url === s.url);
  if (offered !== s.url) { offered = s.url; $("save").reset(); }
  const name = can ? s.station || new URL(s.url).hostname : "";
  if ($("station").defaultValue !== name) $("station").defaultValue = name; // shown until the user types something else
  $("save").hidden = !can;
  if (s.stations) $("empty").hidden = can || s.stations.length > 0;
}
function stations(force) {
  const now = JSON.stringify([state.stations, editing]);
  if (now === drawn && !force) return;
  drawn = now;
  const rows = [...$("list").children];
  if (editing && rows.length && rows.length === state.stations.length && rows.every((row, i) => row.dataset.url === state.stations[i].url)) {
    rows.forEach((row, i) => relabel(row, state.stations[i].name)); // only names changed: keep the buttons, one may just be pressed
    return;
  }
  const parts = () => [...$("list").querySelectorAll("button, input")], old = document.activeElement, place = parts().indexOf(old);
  $("files").hidden = !editing;
  $("export").disabled = !state.stations.length;
  $("edit").textContent = editing ? "Done" : "Edit";
  $("edit").setAttribute("aria-pressed", editing);
  $("list").className = editing ? "editing" : "";
  $("list").replaceChildren(...state.stations.map((x, i) => {
    const row = make("li");
    if (!editing) {
      const b = make("button", x.name, { type: "button", className: "play", onclick: () => send("link", { url: x.url }) });
      b.setAttribute("aria-current", x.url === state.url);
      row.append(b);
      return row;
    }
    row.dataset.url = x.url;
    const here = (how) => change((l) => { // by address: another page may have changed the list meanwhile
      const at = l.findIndex((y) => y.url === x.url);
      if (at < 0) return "This station is no longer in the list.";
      how(l, at);
    });
    const name = labelled(make("input", null, { value: x.name, maxLength: 100 }), "Name of the station");
    name.onchange = () => here((l, at) => { l[at].name = name.value; });
    const button = (text, label, how, off) => {
      const b = make("button", text, { type: "button", disabled: !!off, onclick: () => here(how) });
      b.dataset.label = label;
      return b;
    };
    row.append(name,
      button("↑", "Move up", (l, at) => l.splice(Math.max(0, at - 1), 0, ...l.splice(at, 1)), i === 0),
      button("↓", "Move down", (l, at) => l.splice(at + 1, 0, ...l.splice(at, 1)), i === state.stations.length - 1),
      button("×", "Delete", (l, at) => l.splice(at, 1)));
    relabel(row, x.name);
    return row;
  }));
  // Keep the keyboard focus: on the same button of the same station, or else in the same place
  if (place >= 0) (parts().find((x) => old.type === "button" && x.getAttribute("aria-label") === old.getAttribute("aria-label")) || parts()[place])?.focus();
}
function relabel(row, name) {
  row.firstChild.value = name;
  row.querySelectorAll("button").forEach((b) => labelled(b, `${b.dataset.label} ${name}`));
}
const usable = (url) => { try { return url.length <= 2000 && /^https?:\/\/[^/]/i.test(url) && !!new URL(url).hostname; } catch { return false; } };
function playlist(text) { // M3U: a line with the name, then a line with the address
  const list = [];
  let name = "";
  for (const line of text.split(/[\r\n]+/).map((x) => x.trim())) {
    if (/^#EXTINF:/i.test(line)) name = (line.match(/^[^:]*:(?:"[^"]*"|[^,"])*,(.*)$/) || ["", ""])[1].trim(); // some lists have x="a, b" in front of it
    else if (/^https?:/i.test(line)) { // cut by whole characters: half an emoji can't be saved
      list.push({ name: [...(name || line.split("/")[2] || line)].slice(0, 100).join("").trim(), url: line, bad: !usable(line) });
      name = "";
    }
    else if (line && line[0] !== "#") name = "";
  }
  return list;
}
let changes = Promise.resolve();
function change(how) { // one after the other: each starts from the result of the one before. how can return a reason to do nothing
  return (changes = changes.catch(() => {}).then(async () => {
    const list = state.stations.map((x) => ({ ...x })), no = how(list);
    if (typeof no === "string") say(no);
    const ok = typeof no !== "string" && await send("stations", { stations: list, revision: state.revision }, "PUT");
    if (editing) stations(true);
    return ok;
  }));
}

// ---------- controls ----------
$("toggle").onclick = () => send(state && (state.playing === "playing" || state.playing === "starting") ? "pause" : "play");
$("next").onclick = () => send("next");
$("previous").onclick = () => send("previous");
$("mute").onclick = () => send("mute", { on: !(state && state.mute) });
$("edit").onclick = () => { editing = !editing; put("result", hint); stations(true); };
$("export").onclick = () => {
  const text = "#EXTM3U\n" + state.stations.map((x) => `#EXTINF:-1,${x.name}\n${x.url}\n`).join("");
  const a = make("a", null, { href: URL.createObjectURL(new Blob([text], { type: "audio/x-mpegurl" })), download: "stations.m3u" });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
};
$("import").onclick = () => $("file").click();
$("file").onchange = async () => {
  const file = $("file").files[0];
  if (!file) return;
  const found = file.size < 1e6 ? playlist(await file.text()) : [];
  $("file").value = ""; // so that the same file can be chosen again
  const good = found.filter((x) => !x.bad), bad = found.length - good.length;
  const urls = new Set(state.stations.map((x) => x.url));
  const fresh = good.filter((x) => !urls.has(x.url) && urls.add(x.url)).map(({ name, url }) => ({ name, url }));
  if (fresh.length && !(await change((l) => { l.push(...fresh); }))) return put("result", "Nothing was imported.");
  const known = good.length - fresh.length;
  put("result", !found.length ? "No stations found in this file. It must be an M3U playlist with web addresses."
    : `${fresh.length} added` + (known ? `, ${known} already in the list` : "") + (bad ? `, ${bad} skipped: bad address` : "") + ".");
};
$("volume").oninput = () => {
  busyUntil.volume = Date.now() + 1500;
  $("percent").textContent = $("volume").value + "%";
  waiting.volume ??= setTimeout(() => { waiting.volume = null; send("volume", { percent: +$("volume").value }); }, 150); // at most 7 a second
};
$("position").oninput = () => { busyUntil.position = Date.now() + 5000; $("time").textContent = clock(+$("position").value) + " / " + clock(state.duration); };
$("position").onchange = async () => { await send("seek", { seconds: +$("position").value }); busyUntil.position = 0; };
$("link").onsubmit = async (event) => {
  event.preventDefault();
  if (await send("link", { url: $("url").value.trim() })) $("link").reset();
};
$("save").onsubmit = (event) => {
  event.preventDefault();
  const name = $("station").value.trim(), url = offered; // what the user sees, even if something else has just started
  if (name) change((l) => { l.push({ name, url }); });
};
document.addEventListener("visibilitychange", poll);
setInterval(poll, 1000);
light("off");
poll();
