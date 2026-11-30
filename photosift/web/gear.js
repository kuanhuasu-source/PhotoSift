// Settings lessons for the user's own cameras and lenses. What is known about how each is used is measured by the
// program; a model that knows the equipment writes the lesson from that, as text. Each item says how sure it is.
import { html, useState, useEffect, useCallback, api, fail, useApp, Icon, n0 } from './ui.js';
import { when } from './seminar.js';

const SURE = { high: ['有把握', 'good'], medium: ['大致確定', ''], low: ['不確定，請對照說明書', 'bad'] };
const lookup = (camera, what) => `https://www.google.com/search?q=${encodeURIComponent(`${camera} ${what} 使用說明書`)}`;
const pct = (v) => `${Math.round(v * 100)}%`;
const dist = (items) => items.map((x) => `${x.name} ${pct(x.share)}`).join('、') || '沒有紀錄';

export function Gear() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [d, setD] = useState(null);
  const [on, setOn] = useState(null);
  const [notes, setNotes] = useState('');
  const [sent, setSent] = useState(null);
  const load = useCallback(() => api('/gear').then((r) => {
    setD(r);
    setOn((cur) => cur || Object.fromEntries(r.cameras.slice(0, 2).map((c) => [c.name, true])));
  }).catch(fail), []);
  useEffect(() => { load(); }, [jobTick]);
  if (!d || !on) return html`<p class="muted"><span class="spin"></span> 正在統計你的器材…</p>`;
  const cloud = status ? status.cloud : {};
  const local = status ? status.local : {};
  const chosen = d.cameras.filter((c) => on[c.name]).map((c) => c.name);
  const over = chosen.length > d.max_at_once;
  const write = (mode) => startJob('/gear/write', { cameras: chosen, notes, mode });
  const preview = async () => { try { setSent(await api('/gear/outgoing', { body: { cameras: chosen, notes } })); } catch (e) { fail(e); } };
  const written = d.cameras.filter((c) => d.guides[c.name]).concat(Object.values(d.guides).filter((g) => !d.cameras.some((c) => c.name === g.camera)).map((g) => ({ name: g.camera })));

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>依你的器材寫設定教學</h2>
      <p class="muted">${'「拍攝習慣」告訴你該改什麼，這裡告訴你在自己的相機上怎麼改：用哪個模式、哪個功能、在相機上哪裡設定、從什麼數值開始。'}</p>
      <ul class="plain small muted">
        <li><b>你怎麼拍，是程式量的。</b>${'每台機身和鏡頭用了幾張、常用的模式和光圈、哪些問題反覆出現，都來自照片的拍攝資訊，不是模型猜的。'}</li>
        <li><b>相機怎麼設，是模型寫的。</b>${'模型對各廠牌的選單有相當的了解，但會記錯名稱和位置，不同韌體也可能不一樣。所以每一項都標了它自己的把握度，並附上「查說明書」的連結；標示不確定的，請以相機上看到的為準。'}</li>
        <li><b>只送文字。</b>${'送出去的是下面這些統計數字和器材型號，沒有照片。'}</li>
      </ul>
    </div>

    <div class="card stack">
      <h2>你的器材　<span class="small muted" style="font-weight:400">程式從 ${n0(d.photos)} 張照片讀到的</span></h2>
      ${d.cameras.length === 0 ? html`<p class="muted">${`還沒有讀到帶有相機型號的照片（一台機身至少要有 ${d.min_photos} 張）。請先在設定加入相片資料夾並分析。`}</p>`
        : d.cameras.map((c) => html`<label class="kit ${on[c.name] ? 'on' : ''}" key=${c.name}>
          <input type="checkbox" checked=${!!on[c.name]} onChange=${(e) => { setOn({ ...on, [c.name]: e.target.checked }); setSent(null); }} />
          <div class="stack gap-s grow">
            <div class="row wrap gap-s"><b>${c.name}</b><span class="chip">${c.phone ? '手機' : '相機'}</span>
              <span class="small muted">${n0(c.n)} 張（${pct(c.share)}）${c.span ? `　${c.span[0].slice(0, 7)} 到 ${c.span[1].slice(0, 7)}` : ''}</span>
              ${d.guides[c.name] ? html`<span class="chip local">已有教學　${when(d.guides[c.name].created_at)}</span>` : ''}</div>
            <div class="small muted">曝光模式：${dist(c.program)}　｜　題材：${dist(c.categories)}</div>
            <div class="small muted">光圈：${dist(c.aperture)}　｜　ISO：${dist(c.iso)}</div>
            <div class="row wrap gap-s">${c.problems.length === 0 ? html`<span class="chip good">沒有反覆出現的問題</span>`
              : c.problems.map((p) => html`<span class="chip bad">${p.title}　${n0(p.n)} 張</span>`)}
              ${c.blurry >= 0.05 ? html`<span class="chip">模糊 ${pct(c.blurry)}</span>` : ''}</div>
            ${c.lenses.map((l) => html`<div class="small">鏡頭　<b>${l.name}</b>　<span class="muted">${n0(l.n)} 張${l.focal ? `，${l.focal[0] === l.focal[1] ? l.focal[0] : `${l.focal[0]}–${l.focal[1]}`}mm` : ''}${l.widest ? `，最大光圈 f/${l.widest}（${pct(l.wide_open)} 開到最大）` : ''}，${pct(l.stopped_down)} 縮到 f/11 以上</span></div>`)}
          </div></label>`)}
      ${d.cameras.length > 0 && html`
        <div class="field"><span>補充（選填）：照片裡讀不到的器材，或你想學的事</span>
          <input type="text" maxlength="300" value=${notes} placeholder="例如：我有腳架和 ND 濾鏡；想學拍星空和煙火；常幫小孩拍照"
            onInput=${(e) => { setNotes(e.target.value); setSent(null); }} /></div>
        <div class="row wrap">
          <button class="btn primary" disabled=${running || !chosen.length || over || !cloud.has_key} onClick=${() => write('cloud')}>
            <${Icon} name="cloud" size=${14} /> 請 ${cloud.label || '外部模型'} 寫</button>
          <button class="btn ghost" disabled=${running || !chosen.length || over || !local.ok} title=${local.ok ? '' : local.error} onClick=${() => write('local')}>
            <${Icon} name="chip" size=${14} /> 改用地端模型寫</button>
          <span class="small muted">${over ? `一次最多 ${d.max_at_once} 台，請少勾幾台。` : chosen.length
            ? `選了 ${chosen.length} 台，每台一次請求，外部模型合計約 ${n0(d.est_tokens * chosen.length)} tokens。地端模型免費，但小模型對選單細節比較容易記錯。`
            : '請勾選要寫教學的機身。'}
            ${!cloud.has_key ? html` 還沒有設定外部模型，<a onClick=${() => go('settings')}>前往設定</a>。` : ''}</span>
        </div>
        <details onToggle=${(e) => e.target.open && !sent && preview()}>
          <summary class="small muted" style="cursor:pointer">看看會送出什麼</summary>
          ${sent ? sent.briefs.map((b) => html`<pre class="brief">${b}</pre>`) : html`<p class="small muted">讀取中…</p>`}
        </details>`}
    </div>

    ${written.map((c) => html`<${Lesson} key=${c.name} g=${d.guides[c.name]} />`)}
  </div>`;
}

function Lesson({ g }) {
  const x = g.guide;
  const sure = (s) => html`<span class="chip ${SURE[s][1]}">${SURE[s][0]}</span>`;
  return html`<div class="card stack">
    <div class="row wrap"><h2 class="grow">${g.camera} 的設定教學</h2>
      <span class="small faint">${g.provider === 'local' ? '地端模型' : g.provider}　${g.model || ''}　${when(g.created_at)}</span></div>
    ${x.summary && html`<p><b>${x.summary}</b></p>`}
    ${g.provider === 'local' && html`<p class="note">這份是地端的小模型寫的，它對各機型選單的記憶比較不可靠，請把每一項都對照相機確認。</p>`}

    ${x.base.length > 0 && html`<div><h3>基本設定</h3>
      <table class="table lesson"><thead><tr><th>設定</th><th>建議</th><th>在相機上哪裡</th><th>為什麼</th><th></th></tr></thead>
        <tbody>${x.base.map((b) => html`<tr><td><b>${b.setting}</b></td><td>${b.value}</td>
          <td>${b.where || html`<span class="faint">沒有說明位置</span>`}</td><td class="muted">${b.why}</td>
          <td class="nowrap">${sure(b.sure)}<br/><a class="small" href=${lookup(g.camera, b.setting)} target="_blank" rel="noreferrer">查說明書</a></td></tr>`)}</tbody></table></div>`}

    ${x.fixes.length > 0 && html`<div><h3>針對你反覆出現的問題</h3>
      ${x.fixes.map((f) => html`<div class="fix"><b>${f.problem}</b><ol>${f.steps.map((s) => html`<li>${s}</li>`)}</ol></div>`)}</div>`}

    ${x.recipes.length > 0 && html`<div><h3>你常拍的題材：起手設定</h3>
      <table class="table lesson"><thead><tr><th>題材</th><th>模式</th><th>設定</th><th>什麼時候要改</th></tr></thead>
        <tbody>${x.recipes.map((r) => html`<tr><td><b>${r.scene}</b></td><td>${r.mode}</td><td>${r.settings}</td><td class="muted">${r.note}</td></tr>`)}</tbody></table></div>`}

    ${x.memory && html`<div><h3>把設定存起來</h3><p>${x.memory}</p></div>`}

    ${x.lenses.length > 0 && html`<div><h3>鏡頭</h3>
      ${x.lenses.map((l) => html`<div class="fix"><div class="row wrap gap-s"><b>${l.lens}</b>${sure(l.sure)}
          <a class="small" href=${lookup(l.lens, '規格')} target="_blank" rel="noreferrer">查規格</a></div>
        <p>${l.best}</p>${l.tips.length > 0 && html`<ul>${l.tips.map((t) => html`<li>${t}</li>`)}</ul>`}</div>`)}</div>`}

    <p class="small muted">${x.caveats || '選單的名稱和位置會因韌體版本與介面語言而不同，請以相機實際的畫面為準。'}
      ${g.notes ? `　你當時的補充：${g.notes}` : ''}</p>
  </div>`;
}
