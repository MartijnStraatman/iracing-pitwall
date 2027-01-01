// The demo: the page asks its hub as always, and this answers instead, from a recorded, made-up race (race.json, written by
// build_demo.py). Nothing is sent anywhere and nothing is kept. It runs before the page's own script.
(() => {
  // a browser that keeps nothing for this site: then the page remembers its choices as long as it's open
  for (const name of ["localStorage", "sessionStorage"]) {
    try { window[name].getItem("x"); } catch (e) {
      const kept = {};
      Object.defineProperty(window, name, {value: {getItem: k => k in kept ? kept[k] : null, setItem: (k, v) => { kept[k] = String(v); }, removeItem: k => { delete kept[k]; }}});
    }
  }
  const load = window.fetch.bind(window), RealDate = Date, once = new Map(), files = new Map(), live = new Map();
  let about = null, length = 1, from = %START%, since = performance.now();
  const ready = load("race.json?v=%VERSION%").then(r => r.json()).then(lines => {
    for (const x of lines) {
      if (x.k === "about") about = x;
      else if (x.k === "once") once.set(x.u, x.v);
      else if (x.k === "file") files.set(x.u, x.f);
      else if (x.k === "live") live.set(x.u, {first: x.v, steps: [], i: 0, v: x.v});
      else { live.get(x.u).steps.push(x); length = Math.max(length, x.t + 1); }
    }
    since = performance.now();
  });
  // seconds into the recording; at its end it starts again. The page's clock goes with it.
  const second = () => (from + (performance.now() - since) / 1000) % length;
  const now = () => about ? (about.at + second()) * 1000 : RealDate.now();
  window.Date = class extends RealDate {
    constructor(...a) { if (a.length) super(...a); else super(now()); }
    static now() { return now(); }
  };
  // an answer and what changed in it: {s: value}, {d: {key: change}, x: [keys gone]} or {l: {index: change}}
  const change = (v, d) => {
    if ("s" in d) return d.s;
    const out = Array.isArray(v) ? v.slice() : {...v};
    for (const [k, x] of Object.entries(d.d || d.l)) out[k] = change(out[k], x);
    for (const k of d.x || []) delete out[k];
    return out;
  };
  const at = (a, t) => {
    if (a.i && a.steps[a.i - 1].t > t) { a.i = 0; a.v = a.first; }       // back in time: from the start again
    while (a.i < a.steps.length && a.steps[a.i].t <= t) a.v = change(a.v, a.steps[a.i++].d);
    return a.v;
  };
  const answer = (v, status = 200) => new Response(JSON.stringify(v), {status, headers: {"Content-Type": "application/json"}});
  window.fetch = async (path, o = {}) => {
    const u = new URL(path, location.href);
    if (!u.pathname.startsWith("/api/")) return load(path, o);
    await ready;
    if (o.method && o.method !== "GET") return answer({error: "This is a demo: nothing is saved."}, 403);
    const q = [...u.searchParams].filter(([k, v]) => k !== "team" && !(k === "session" && v === about.key));
    const key = u.pathname + "?" + q.map(x => x.join("=")).sort().join("&");
    if (live.has(key)) return answer(at(live.get(key), second()));
    if (files.has(key)) return load(files.get(key));
    if (once.has(key)) return answer(once.get(key), once.get(key).error ? 404 : 200);
    console.warn("not in the demo:", key);
    return answer({error: "This choice isn't in the demo."}, 404);
  };
  // links straight to the hub: there's no file behind them
  document.addEventListener("click", e => {
    if (e.target.closest?.('a[href^="/api/"]')) { e.preventDefault(); toast("This is a demo: there's nothing to download here."); }
  }, true);
  window.demo = {go: s => { from = s; since = performance.now(); }, second, at: (key, t) => at(live.get(key), t)};
})();
