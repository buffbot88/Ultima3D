// Dashboard renderer: talks to main only through window.dash (preload bridge).
'use strict';

const logEl = document.getElementById('log');
function log(msg) {
  logEl.textContent += `${new Date().toLocaleTimeString()} ${msg}\n`;
  logEl.scrollTop = logEl.scrollHeight;
}

function activateTab(name) {
  document.querySelectorAll('nav button').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tab').forEach((s) => s.classList.toggle('active', s.id === `tab-${name}`));
  localStorage.setItem('dash.tab', name);
  if (name === 'tools') refreshTools();
}

document.querySelectorAll('nav button').forEach((b) => {
  b.addEventListener('click', () => activateTab(b.dataset.tab));
});
activateTab(localStorage.getItem('dash.tab') || 'daemon');

function setDot(state, text) {
  document.getElementById('daemon-dot').className = `dot ${state}`;
  document.getElementById('status-chip').className = `chip ${state}`;
  document.getElementById('daemon-text').textContent = text;
}

window.dash.onTray((state) => {
  if (state === 'busy') setDot('busy', 'busy — job running');
  else if (state === 'idle') setDot('idle', 'idle');
  else setDot('off', 'daemon off');
});

function fmtDur(seconds) {
  const total = Math.max(0, Math.round(seconds || 0));
  const m = Math.floor(total / 60);
  return m ? `${m}m ${total % 60}s` : `${total}s`;
}

async function refreshStatus() {
  const s = await window.dash.status();
  const card = document.getElementById('status-card');
  if (!s || s.ok === false) {
    setDot('off', 'offline');
    card.innerHTML = `<h3>Daemon offline</h3>
      <p class="muted">Nothing answering on 127.0.0.1:8791. Press Start to boot it.</p>`;
    return;
  }
  setDot(s.busy ? 'busy' : 'idle', s.busy ? 'busy — job running' : 'idle');
  const sess = s.session || {};
  const limit = sess.limit_minutes ?? 40;
  const remaining = Math.max(0, sess.remaining_seconds ?? 0);
  const pct = Math.min(100, (remaining / (limit * 60)) * 100);
  const loaded = Object.entries((s.modules || {}).loaded || {});
  const on = loaded.filter(([, v]) => v).map(([k]) => k);
  card.innerHTML = `
    <div class="hero-head">
      <div>
        <span class="eyebrow">Daemon</span>
        <h2>${s.busy ? 'Working' : 'Ready'}</h2>
      </div>
      <span class="chip ${s.busy ? 'busy' : 'ok'}">${s.busy ? 'job running' : 'accepting calls'}</span>
    </div>
    <div class="stats">
      <div class="stat"><span class="k">Tools</span><b>${s.tools ?? '—'}</b></div>
      <div class="stat"><span class="k">Modules on</span><b>${on.length}/${loaded.length || '—'}</b></div>
      <div class="stat"><span class="k">Session left</span><b>${fmtDur(remaining)}</b></div>
      <div class="stat"><span class="k">Elapsed</span><b>${fmtDur(sess.elapsed_seconds)}</b></div>
    </div>
    <div class="bar" title="session budget"><i style="width:${pct.toFixed(1)}%"></i></div>
    <p class="meta">budget ${limit} min per run · loaded: ${on.join(', ') || 'none'}</p>`;
}

async function refreshModules() {
  const m = await window.dash.modules();
  const list = document.getElementById('module-list');
  if (!m || m.ok === false) { list.innerHTML = '<div class="card"><p>Daemon unreachable.</p></div>'; return; }
  const flags = m.flags || {}, loaded = m.loaded || {};
  const desc = {
    procedural: 'Built-in Blender worker backend (create_3d, render_asset, finalize_asset…).',
    live: 'Live Blender GUI tools over the user\'s open Blender instance.',
    gimp: 'GIMP batch Script-Fu tools (status, exec, textures).',
    godot: 'Godot editor bridge tools (scene tree, run, screenshots).',
  };
  list.innerHTML = '';
  for (const [name, on] of Object.entries(flags)) {
    const div = document.createElement('div');
    div.className = 'card';
    div.innerHTML = `<div class="switch"><button class="${on ? 'on' : ''}">${on ? 'enabled' : 'disabled'}</button></div>
      <h3>${name} <span class="pill">loaded: ${loaded[name] ? 'yes' : 'no'}</span></h3><p>${desc[name] || ''}</p>`;
    div.querySelector('button').addEventListener('click', async () => {
      const r = await window.dash.setModule(name, !on);
      log(`${name} -> ${!on ? 'enabled' : 'disabled'}: ${r.ok ? 'ok (restart daemon to apply)' : r.error}`);
      refreshModules();
    });
    list.appendChild(div);
  }
}

async function refreshSkills() {
  const s = await window.dash.skills();
  const list = document.getElementById('skill-list');
  if (!s || s.ok === false) { list.innerHTML = '<div class="card"><p>Daemon unreachable.</p></div>'; return; }
  list.innerHTML = '';
  for (const sk of s.skills || []) {
    const div = document.createElement('div');
    div.className = 'card';
    const pin = sk.pin ? sk.pin.slice(0, 12) : '—';
    div.innerHTML =
      `<div class="switch">
         <button data-act="toggle" class="${sk.enabled ? 'on' : ''}">${sk.enabled ? 'enabled' : 'disabled'}</button>
         <button data-act="update">update</button>
       </div>
       <h3>${sk.id} <span class="pill">${sk.kind}</span> <span class="pill">${sk.license || '?'}</span></h3>
       <p>${sk.description || ''}</p>
       <p class="meta">pin: ${pin} · installed: ${sk.installed ? 'yes' : 'no'}</p>
       ${sk.note ? `<p class="meta">note: ${sk.note}</p>` : ''}`;
    div.querySelector('[data-act="toggle"]').addEventListener('click', async () => {
      const r = await window.dash.setSkill(sk.id, !sk.enabled);
      log(`${sk.id} -> ${!sk.enabled ? 'enabled' : 'disabled'}: ${r.ok ? 'ok' : r.error}`);
      refreshSkills();
    });
    div.querySelector('[data-act="update"]').addEventListener('click', async () => {
      log(`updating ${sk.id} (dry run)…`);
      const r = await window.dash.updateSkill(sk.id, false);
      log(`${sk.id}: ${JSON.stringify(r).slice(0, 300)}`);
      refreshSkills();
    });
    list.appendChild(div);
  }
}

let toolCache = [];

function renderTools() {
  const q = document.getElementById('tool-search').value.trim().toLowerCase();
  const hits = toolCache.filter((t) =>
    !q || t.name.toLowerCase().includes(q) || (t.description || '').toLowerCase().includes(q));
  document.getElementById('tool-count').textContent =
    `${hits.length} of ${toolCache.length} tools`;
  document.getElementById('tool-list').innerHTML = hits.length
    ? hits.map((t) => `<div class="card tool"><h3>${t.name}</h3>${t.description ? `<p class="meta">${t.description}</p>` : ''}</div>`).join('')
    : '<div class="card"><p class="muted">No tool matches that search.</p></div>';
}

async function refreshTools() {
  const r = await window.dash.tools();
  if (!r || r.ok === false) {
    document.getElementById('tool-list').innerHTML =
      '<div class="card"><p class="muted">Daemon unreachable.</p></div>';
    return;
  }
  toolCache = r.tools || [];
  renderTools();
}

document.getElementById('tool-search').addEventListener('input', renderTools);
document.getElementById('btn-tools-refresh').addEventListener('click', refreshTools);

async function refreshAll() {
  await refreshStatus(); await refreshModules(); await refreshSkills(); await refreshTools();
}

document.getElementById('btn-start').addEventListener('click', async () => {
  log('starting daemon…'); const r = await window.dash.daemon('start'); log(JSON.stringify(r)); refreshAll();
});
document.getElementById('btn-restart').addEventListener('click', async () => {
  log('restarting daemon…'); const r = await window.dash.daemon('restart'); log(JSON.stringify(r)); refreshAll();
});
document.getElementById('btn-stop').addEventListener('click', async () => {
  log('stopping daemon…'); const r = await window.dash.daemon('stop'); log(JSON.stringify(r)); refreshAll();
});
document.getElementById('btn-output').addEventListener('click', () => window.dash.openOutput());
document.getElementById('btn-refresh').addEventListener('click', refreshAll);
document.getElementById('btn-update-all-dry').addEventListener('click', async () => {
  log('checking all skills (dry run)…');
  const r = await window.dash.updateAll(false);
  log(JSON.stringify(r).slice(0, 600)); refreshSkills();
});
document.getElementById('btn-update-all-live').addEventListener('click', async () => {
  if (!window.confirm('Fetch live updates for all git skills?')) return;
  log('updating all skills (live)…');
  const r = await window.dash.updateAll(true);
  log(JSON.stringify(r).slice(0, 600)); refreshSkills();
});

refreshAll();
setInterval(refreshStatus, 5000);
