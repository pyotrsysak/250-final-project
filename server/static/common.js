// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Shared by every page: formatting, event sentences, the top bar's home/away control, toasts.

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtDist = m => m < 1000 ? `${Math.round(m)} m` : `${(m / 1000).toFixed(1)} km`;
const cap = s => s ? s[0].toUpperCase() + s.slice(1) : s;

function ago(ts) {
    if (!ts) return 'never';
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 5) return 'just now';
    if (s < 60) return `${Math.round(s)} s ago`;
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    const d = new Date(ts * 1000), today = new Date();
    const t = d.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
    if (d.toDateString() === today.toDateString()) return `today ${t}`;
    const y = new Date(today); y.setDate(today.getDate() - 1);
    if (d.toDateString() === y.toDateString()) return `yesterday ${t}`;
    return d.toLocaleDateString([], {weekday: 'short', month: 'short', day: 'numeric'}) + ' ' + t;
}
const clock = ts => new Date(ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit', second: '2-digit'});
// Relative times live in [data-ago] spans and tick on their own, so lists don't need re-rendering.
function tickAgo() { document.querySelectorAll('[data-ago]').forEach(el => { el.textContent = ago(+el.dataset.ago); }); }
setInterval(tickAgo, 1000);

// One event → a plain sentence. Routine noise (person seen/gone) is marked so feeds can hide it.
function describe(e) {
    const d = e.details || {}, where = e.where ? esc(cap(e.where)) : 'a camera', item = esc(e.item || '');
    switch (e.type) {
        case 'item_added':     return {ico: '＋', tone: 'info', text: `<b>${cap(item)}</b> appeared on ${where}`};
        case 'item_removed':   return {ico: '－', tone: '', text: `<b>${cap(item)}</b> ${/[^s]s$/.test(e.item || '') ? 'were' : 'was'} taken from ${where}`};
        case 'forgotten_item': return {ico: '⚠️', tone: 'warn', text: `You left your <b>${item}</b> on ${where}`};
        case 'departure':      return {ico: '🚪', tone: 'bad', text: '<b>You left home</b>',
                                       sub: d.reason === 'location' ? `${esc(d.who || 'Phone')} was ${fmtDist(d.distance_m)} from home`
                                          : d.reason === 'manual' ? 'Set away by hand' : 'Nobody seen on camera'};
        case 'home':           return {ico: '🏠', tone: 'good', text: '<b>Back home</b>',
                                       sub: d.reason === 'location' ? 'Phone came back within range' : 'Set home by hand'};
        case 'intrusion':      return {ico: '🚨', tone: 'bad', text: `<b>${d.person_conf ? 'Someone' : 'Movement'}</b> at ${where} while you were away`};
        case 'battery_low':    return {ico: '🔋', tone: 'warn', text: '<b>Laptop battery low</b>'};
        case 'unplugged':      return {ico: '🔌', tone: 'warn', text: '<b>Laptop unplugged</b> while away'};
        case 'person_entered': return {ico: '👤', tone: '', text: `Someone at ${where}`, noise: true};
        case 'person_left':    return {ico: '👤', tone: '', text: 'Nobody on camera', noise: true};
        default:               return {ico: '•', tone: '', text: esc(e.type.replace(/_/g, ' '))};
    }
}

// ---------- top bar: home / away ----------
let awayNow = false;
function renderStatus(away, p) {
    awayNow = away;
    p = p || {};
    const chip = document.getElementById('stateChip'), where = document.getElementById('stateWhere'), btn = document.getElementById('awayBtn');
    if (!chip) return;
    const loc = p.location || {};
    const people = (loc.people || []).map(x => `${esc(x.name)} ${x.inside ? 'is home' : 'is ' + fmtDist(x.dist_m) + ' away'}`).join(' · ');
    if (away && p.alerts_armed_in_s != null) {
        chip.className = 'chip-state arming'; chip.textContent = `Away · alerts in ${Math.ceil(p.alerts_armed_in_s)} s`;
    } else if (away) {
        chip.className = 'chip-state away'; chip.textContent = '🔒 Away · watching';
    } else {
        chip.className = 'chip-state home'; chip.textContent = '🏠 Home';
    }
    where.innerHTML = people ? `📍 ${people}<small>from Telegram live location</small>`
        : loc.home_set ? '📍 Location not shared<small>Share live location with the bot</small>'
        : '📍 Home not set<small>Send /sethome to the bot</small>';
    btn.textContent = away ? "I'm back" : "I'm leaving";
    btn.className = away ? 'btn' : 'btn primary';
}
async function toggleAway() {
    const r = await fetch('/api/away', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({away: !awayNow})});
    const p = await r.json();
    renderStatus(p.away, p);
    toast(p.away ? 'Away mode on: checking what you left behind' : 'Welcome back: away mode off');
}
// Pages that don't poll /api/live keep the top bar fresh with the small /api/away
function pollStatus() {
    const go = async () => { try { const p = await (await fetch('/api/away')).json(); renderStatus(p.away, p); } catch (e) { console.error(e); } };
    go(); setInterval(go, 3000);
}

function toast(msg) {
    let t = document.getElementById('toast');
    if (!t) { t = document.createElement('div'); t.id = 'toast'; t.className = 'toast'; document.body.appendChild(t); }
    t.textContent = msg; t.classList.add('show');
    clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2600);
}

async function api(url, opts) {
    const r = await fetch(url, opts && opts.body ? {headers: {'Content-Type': 'application/json'}, ...opts} : opts);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || r.statusText);
    return j;
}
