import { html, useState, useEffect, useRef, api, fail, toast, useApp, Icon, n0, fmtDay, FLAW, thumb } from './ui.js';
import { PhotoViewer } from './library.js';

const TABS = [['cleanup', '清理'], ['events', '事件'], ['places', '地點'], ['themes', '主題'], ['groups', '連拍與重複'], ['flaws', '技術瑕疵']];

export function Organize({ tab }) {
  const { go, status } = useApp();
  return html`<div class="page">
    <div class="page-head"><h1>整理</h1>
      <span class="sub">這裡的分類都是虛擬相簿，只存在 PhotoSift 的資料庫裡，原始檔的位置不會改變；只有「清理」在你確認後會把勾選的照片移到垃圾桶。</span></div>
    <div class="tabs">${TABS.map(([k, l]) => html`<button class="tab ${tab === k ? 'on' : ''}" onClick=${() => go('organize', k)}>${l}</button>`)}</div>
    ${status && !status.analysed
      ? html`<div class="empty"><p>分析照片之後，這裡會出現自動整理的結果。</p></div>`
      : html`${tab === 'events' && html`<${Events} />`}${tab === 'themes' && html`<${Themes} />`}
          ${tab === 'groups' && html`<${Groups} />`}${tab === 'places' && html`<${Places} />`}${tab === 'flaws' && html`<${Flaws} />`}${tab === 'cleanup' && html`<${Cleanup} />`}`}
  </div>`;
}

function Events() {
  const { openLibrary, jobTick } = useApp();
  const [list, setList] = useState(null);
  const [editing, setEditing] = useState(null);
  const load = () => api('/events').then(setList).catch(fail);
  useEffect(() => { load(); }, [jobTick]);
  if (!list) return null;
  const save = async (e, title) => {
    setEditing(null);
    if (!title.trim() || title === e.title) return;
    try { await api('/events/' + e.id, { method: 'PATCH', body: { title } }); load(); } catch (err) { fail(err); }
  };
  return html`<div class="albums">${list.map((e) => html`<div class="album" key=${e.id}>
    <div class="cover" onClick=${() => openLibrary({ event: e.id, sort: 'time' })}>${e.cover_id && html`<img loading="lazy" src=${thumb(e.cover_id)} alt="" />`}</div>
    <div class="meta">
      <div class="title">
        ${editing === e.id
          ? html`<input type="text" autofocus value=${e.title} onBlur=${(ev) => save(e, ev.target.value)}
              onKeyDown=${(ev) => { if (ev.key === 'Enter') ev.target.blur(); if (ev.key === 'Escape') setEditing(null); }} />`
          : html`<span class="grow ellipsis" title=${e.title} onClick=${() => openLibrary({ event: e.id, sort: 'time' })}>${e.title}</span>
              <button class="btn ghost sm" title="重新命名" onClick=${() => setEditing(e.id)}><${Icon} name="edit" size=${13} /></button>`}
      </div>
      <div class="small muted">${n0(e.count)} 張${e.start_ts && fmtDay(e.start_ts) !== fmtDay(e.end_ts) ? `　${fmtDay(e.start_ts)}～${fmtDay(e.end_ts).slice(5)}` : ''}
        ${e.user_title === 2 ? html`　<span class="chip local" title="這個名稱是地端模型依照片內容取的">地端模型命名</span>` : ''}</div>
    </div>
  </div>`)}</div>`;
}

function Places() {
  const { status, jobTick, running, startJob, openLibrary } = useApp();
  const [scope, setScope] = useState('picks');
  const [d, setD] = useState(null);
  const [limit, setLimit] = useState(null);
  const [typed, setTyped] = useState({});
  const [view, setView] = useState(null);
  const load = () => api('/places?scope=' + scope).then(setD).catch(fail);
  useEffect(() => { load(); }, [jobTick, scope]);
  if (!d) return null;
  const p = d.plan;
  const local = status ? status.local : {};
  const n = limit ?? Math.min(p.todo, 100);
  const answer = async (q, text) => {
    try { const r = await api(`/places/questions/${q.id}`, { body: { text } }); toast(text ? `${r.photos} 張照片的地點設為「${r.place}」。` : '維持模型的猜測。'); load(); } catch (e) { fail(e); }
  };
  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>每張照片的地點描述</h2>
      <p class="muted">${'地端模型看 GPS 查到的城市和照片內容，替每一組在同一個地方拍的照片寫一句地點描述，例如「日本京都 東山的石板坡道」。叫得出名字的景點只在畫面看得出來時才寫；沒把握或沒有 GPS 的，會在下面問你。全部在這台電腦上執行，不花 token，照片和位置都不會送出去。'}</p>
      <p class="small muted">${'描述會出現在照片資訊裡、可以用文字搜尋，也會成為作品說明和投稿資料裡的「拍攝地點」（模型沒把握的猜測不會用在那裡，會改用 GPS 查到的城市）。你寫的地點不會被模型覆蓋。'}</p>
      <div class="row wrap">
        <label class="opt"><input type="radio" name="pscope" checked=${scope === 'picks'} onChange=${() => { setScope('picks'); setLimit(null); }} /><span><b>我挑選的照片</b></span></label>
        <label class="opt"><input type="radio" name="pscope" checked=${scope === 'all'} onChange=${() => { setScope('all'); setLimit(null); }} /><span><b>整個相片庫</b>　<span class="small muted">去除連拍重複和淘汰的</span></span></label>
      </div>
      <div class="row wrap">
        <div class="field" style="width:220px"><span>這次處理幾組（還有 ${n0(p.todo)} 組）</span>
          <input type="number" min="1" value=${n} onInput=${(e) => setLimit(e.target.value)} /></div>
        <button class="btn local" disabled=${running || !local.ok || !p.todo} title=${local.ok ? '' : local.error}
          onClick=${() => startJob('/places/describe', { scope, limit: +n || 0 })}><${Icon} name="chip" size=${14} /> 開始判斷地點</button>
        <span class="small muted">${`這個範圍 ${n0(p.photos)} 張照片分成 ${n0(p.groups)} 組（同一次外出、彼此相距 1 公里內的算一組），已有描述的 ${n0(p.described)} 張。`}
          ${p.no_gps ? `其中 ${n0(p.no_gps)} 張沒有 GPS，只能從畫面判斷，每一組都會問你。` : ''}</span>
      </div>
    </div>

    <div class="card stack">
      <h2>想問你的　${d.questions.length ? `${d.questions.length} 組` : ''}</h2>
      ${d.questions.length === 0 ? html`<p class="muted">目前沒有問題。</p>`
        : html`<p class="small muted">點選一個答案或自己寫，整組照片都會套用。「先用模型的猜測」會保留它寫的描述，之後重新判斷時還會再問。</p>
          ${d.questions.map((q) => html`<div class="pq" key=${q.id}>
            <div class="minis">${q.shown.map((id) => html`<img loading="lazy" src=${thumb(id)} alt="" onClick=${() => setView({ ids: q.photo_ids, index: q.photo_ids.indexOf(id) })} />`)}</div>
            <div class="stack gap-s grow">
              <div><b>${q.question}</b>　<span class="small muted">${q.photo_ids.length} 張${q.near ? `，GPS 在${q.near}附近` : '，沒有 GPS'}</span></div>
              ${q.guess && html`<span class="small muted">模型的猜測：${q.guess}</span>`}
              <div class="row wrap gap-s">${q.options.map((o) => html`<span class="chip pick" onClick=${() => answer(q, o)}>${o}</span>`)}</div>
              <div class="row gap-s"><input type="text" class="grow" placeholder="自己寫，例如：京都 金閣寺 鏡湖池畔" value=${typed[q.id] || ''}
                  onInput=${(e) => setTyped({ ...typed, [q.id]: e.target.value })} onKeyDown=${(e) => e.key === 'Enter' && e.target.value.trim() && answer(q, e.target.value.trim())} />
                <button class="btn sm primary" disabled=${!(typed[q.id] || '').trim()} onClick=${() => answer(q, typed[q.id].trim())}>確定</button>
                <button class="btn sm ghost" onClick=${() => answer(q, null)}>先用模型的猜測</button></div>
            </div></div>`)}`}
    </div>

    ${d.recent.length > 0 && html`<div class="card stack"><h2>已經有的地點</h2>
      <div class="row wrap gap-s">${d.recent.map((r) => html`<span class="chip ${r.place_by === 'user' ? 'local' : ''}" style="cursor:pointer" title="在圖庫裡找出這些照片"
        onClick=${() => openLibrary({ q: r.place_desc })}>${r.place_desc}　${n0(r.n)} 張${r.place_by === 'user' ? '　你寫的' : ''}</span>`)}</div></div>`}
    ${view && html`<${PhotoViewer} ids=${view.ids} index=${view.index} onClose=${() => setView(null)} />`}
  </div>`;
}

function Themes() {
  const { openLibrary, jobTick } = useApp();
  const [list, setList] = useState(null);
  useEffect(() => { api('/categories').then(setList).catch(fail); }, [jobTick]);
  if (!list) return null;
  return html`<div class="albums">${list.map((c) => html`<div class="album" key=${c.key} onClick=${() => openLibrary({ category: c.key, sort: 'score' })}>
    <div class="cover">${c.cover && html`<img loading="lazy" src=${thumb(c.cover)} alt="" />`}</div>
    <div class="meta"><div class="title">${c.label}</div><div class="small muted">${n0(c.count)} 張</div></div>
  </div>`)}</div>`;
}

function Groups() {
  const { jobTick } = useApp();
  const [data, setData] = useState(null);
  const [view, setView] = useState(null);
  const load = () => api('/groups?limit=60').then(setData).catch(fail);
  useEffect(() => { load(); }, [jobTick]);
  if (!data) return null;
  const setBest = async (gid, pid) => {
    try { await api(`/groups/${gid}/best/${pid}`, { method: 'POST' }); load(); } catch (e) { fail(e); }
  };
  if (!data.groups.length) return html`<div class="empty"><p>沒有找到連拍或重複的照片。</p></div>`;
  return html`<div>
    <p class="note local" style="margin-bottom:14px">幾秒內連續拍下、畫面相近的照片會歸成一組，另外也會找出不同資料夾裡的重複檔。每組只有「保留」的那張會進入後續的標註與比賽選片；其他張仍在圖庫裡，沒有被刪除。點另一張的「改用這張」可以換掉。</p>
    <p class="small muted" style="margin-bottom:10px">共 ${n0(data.total)} 組${data.total > data.groups.length ? `，顯示最近的 ${data.groups.length} 組` : ''}</p>
    ${data.groups.map((g) => html`<div class="group" key=${g.id}>
      <div class="small muted">${g.photos.length} 張　${(g.photos[0].taken_at || '').replace('T', ' ').slice(0, 16)}</div>
      <div class="members">${g.photos.map((p) => html`<div class="member ${p.is_best ? 'best' : ''}">
        <img loading="lazy" src=${thumb(p.id)} alt="" onClick=${() => setView({ ids: g.photos.map((x) => x.id), index: g.photos.indexOf(p) })} />
        <div class="foot">
          ${p.is_best ? html`<span class="chip local">保留</span>` : html`<button class="btn sm" onClick=${() => setBest(g.id, p.id)}>改用這張</button>`}
          <span class="grow"></span>
          <span title="清晰度">清晰 <b class="num">${Math.round(p.sharp ?? 0)}</b></span>
          ${(p.flags || []).map((f) => html`<span class="chip bad">${FLAW[f]}</span>`)}
        </div></div>`)}</div>
    </div>`)}
    ${view && html`<${PhotoViewer} ids=${view.ids} index=${view.index} onClose=${() => { setView(null); load(); }} />`}
    ${!view && html`<${Peek} at=${peek.at} />`}
  </div>`;
}

function Flaws() {
  const { openLibrary, jobTick } = useApp();
  const [f, setF] = useState(null);
  useEffect(() => { api('/facets').then((d) => setF(d.flaws)).catch(fail); }, [jobTick]);
  if (!f) return null;
  const desc = { blurry: '整張都不清楚，可能是手震或失焦。', overexposed: '大面積過亮，細節已經消失。', underexposed: '整張太暗，而且沒有亮部。', low_contrast: '灰濛濛的，明暗差距很小。' };
  return html`<div class="stack">
    <p class="note local">這些是從畫面直接量出來的，不需要任何模型。剪影、長曝光這類刻意的拍法有時也會被標記，所以這裡只是標記，不會自動淘汰。你可以點進去逐張確認，按 <span class="kbd">X</span> 淘汰。</p>
    <div class="albums">${Object.entries(FLAW).map(([k, label]) => html`<div class="card" style="cursor:pointer" onClick=${() => openLibrary({ quality: k, sort: 'tech' })}>
      <div class="row"><h2 class="grow">${label}</h2><b class="num" style="font-size:20px">${n0(f[k])}</b></div>
      <p class="small muted">${desc[k]}</p></div>`)}</div>
  </div>`;
}

// Clearing out the obvious misses right after a scan: ticked ones go to the system Trash in one go.
const mbs = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(2)} GB` : `${(n / 1e6).toFixed(0)} MB`);

// One character per reason, so a ticked tile says at a glance why it is going.
const WHY = {
  misfire: ['空', '誤按或拍空'], burst: ['串', '比同串最清楚的糊'], blurry: ['糊', '模糊'],
  dark: ['暗', '太暗'], bright: ['曝', '過曝'], model: ['構', '構圖'],
};
const PROBLEM = { 模糊: '糊', 手震: '糊', 失焦: '糊', 太暗: '暗', 過曝: '曝', 誤按: '空', 主體被切掉: '構', 歪斜: '構', 沒有主體: '構', 被擋住: '構' };

function badges(it) {
  const out = new Map();
  for (const r of it.reasons) {
    const [c, t] = WHY[r.k];
    const was = out.get(c);
    if (!was || r.level === 'sure') out.set(c, { c, t: `${r.level === 'sure' ? '確定' : '可疑'}・${t}${r.detail ? `：${r.detail}` : ''}`, cls: r.level });
  }
  const m = it.model;
  if (m && m.delete) {
    for (const p of m.problems) {
      const c = PROBLEM[p];
      if (c) out.set(c, { c, t: `地端模型：${p}`, cls: 'sure model' });
    }
    if (!m.problems.length) out.set('構', { c: '構', t: `地端模型：${m.why || '該刪'}`, cls: 'sure model' });
  }
  return [...out.values()];
}

const best = (it) => (it.reasons.find((r) => r.k === 'burst' && r.best) || {}).best;

function caption(it) {
  const m = it.model;
  if (m && m.why) return `模型：${m.why}`;
  const r = it.reasons.find((x) => x.level === 'sure') || it.reasons[0];
  if (!r) return '';
  const fallback = { dark: '曝光不足，可能是夜景或剪影', bright: '亮部沒有細節', model: '構圖分數低' }[r.k] || WHY[r.k][1];
  return r.detail || fallback;  // the badge already names the reason
}

// Hovering a tile shows the photo large beside the grid, with a loupe at about actual pixels that follows the
// mouse; for a softer burst frame the burst's sharpest frame sits beside it at the same spot. Space flips 刪／留.
function usePeek(onToggle) {
  const [at, setAt] = useState(null);
  const timer = useRef(0);
  const cur = useRef(null);
  const toggle = useRef(onToggle);
  toggle.current = onToggle;
  useEffect(() => {
    const key = (e) => {
      if (e.key !== ' ' || !cur.current || /INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
      e.preventDefault();
      toggle.current(cur.current.it);
    };
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, []);
  const show = (it, e) => {
    const img = e.currentTarget;
    const r = img.getBoundingClientRect();
    // the thumbnail is cropped to 3:2 (object-fit: cover): map the mouse back to the whole photo
    const nw = img.naturalWidth || 3, nh = img.naturalHeight || 2;
    const k = Math.max(r.width / nw, r.height / nh);
    const fx = Math.min(1, Math.max(0, (e.clientX - r.left - (r.width - nw * k) / 2) / (nw * k)));
    const fy = Math.min(1, Math.max(0, (e.clientY - r.top - (r.height - nh * k) / 2) / (nh * k)));
    const next = { it, fx, fy, left: e.clientX > window.innerWidth / 2 };
    clearTimeout(timer.current);
    if (cur.current) { cur.current = next; setAt(next); return; }
    timer.current = setTimeout(() => { cur.current = next; setAt(next); }, 140);  // not while the mouse only passes over
  };
  const hide = () => {
    clearTimeout(timer.current);
    timer.current = setTimeout(() => { cur.current = null; setAt(null); }, 120);
  };
  const refresh = (items) => {  // after a toggle, show the tile's new state
    if (!cur.current) return;
    const it = items.find((x) => x.photo_id === cur.current.it.photo_id);
    if (it) { cur.current = { ...cur.current, it }; setAt(cur.current); }
  };
  return { at, show, hide, refresh };
}

function Peek({ at }) {
  if (!at) return null;
  const { it, fx, fy } = at;
  const b = best(it);
  const big = (id) => `/api/preview/${id}?px=2400`;
  const pos = `${(fx * 100).toFixed(1)}% ${(fy * 100).toFixed(1)}%`;
  const m = it.model;
  return html`<div class="peek ${at.left ? 'left' : ''} ${it.on ? 'drop' : ''}">
    <div class="row"><span class="why">${badges(it).map((x) => html`<b key=${x.c} class=${x.cls}>${x.c}</b>`)}</span>
      <b class="grow ellipsis">${it.file}</b><span class="tick ${it.on ? 'on' : ''}">${it.on ? '要刪' : '留著'}</span></div>
    <div class="small muted">${[...it.reasons.map((r) => `${WHY[r.k][1]}${r.detail ? `：${r.detail}` : ''}`),
      m && `地端模型：${m.delete ? '該刪' : m.intended ? '刻意的拍法，可以留' : '可以留'}${m.why ? `（${m.why}）` : ''}`,
      it.protect && '這串最清楚的一張'].filter(Boolean).join('　')}</div>
    <div class="peekall" style=${{ backgroundImage: `url(${big(it.photo_id)}), url(${thumb(it.photo_id)})` }}>
      <i style=${{ left: `${fx * 100}%`, top: `${fy * 100}%` }}></i></div>
    <div class="loupes">
      <div><div class="loupe" style=${{ backgroundImage: `url(${big(it.photo_id)})`, backgroundPosition: pos }}></div><span>這張・放大</span></div>
      ${b && html`<div><div class="loupe" style=${{ backgroundImage: `url(${big(b)})`, backgroundPosition: pos }}></div><span>這串最清楚的・同一個位置</span></div>`}
    </div>
    <div class="small faint">在縮圖上移動滑鼠看不同位置；按空白鍵切換刪／留</div>
  </div>`;
}

function Cleanup() {
  const { jobTick, startJob, status } = useApp();
  const [d, setD] = useState(null);
  const [all, setAll] = useState(false);
  const [view, setView] = useState(null);
  const peek = usePeek((it) => sel([it.photo_id], !it.on));
  const load = () => api('/cleanup').then(setD).catch(fail);
  useEffect(() => { load(); }, [jobTick]);
  if (!d) return null;
  const local = status ? status.local : {};
  const sel = (ids, v) => api('/cleanup/select', { body: { ids, sel: v } })
    .then((x) => { setD(x); peek.refresh(x.groups.flatMap((g) => g.items)); }).catch(fail);
  const ids = d.groups.flatMap((g) => g.items.map((it) => it.photo_id));
  const trash = () => {
    if (!window.confirm(`把勾選的 ${d.selected} 張照片（約 ${mbs(d.bytes)}）移到垃圾桶？\n\n原始檔（和旁邊同名的 RAW）會移到 Mac 的垃圾桶，清空垃圾桶之前都可以「放回原處」；同時從 PhotoSift 移除。`)) return;
    startJob('/cleanup/trash');
  };
  const n = all ? d.unlooked : d.to_check;
  const mins = Math.max(1, Math.ceil((n * 6) / 60));
  return html`<div class="stack">
    <p class="note local">分析完先把明顯的失誤清掉，後面的標註、選片、聚會和比賽都會快很多。畫面量測（不需要模型）找模糊、太暗、過曝、誤按，以及連拍裡比同一串最清楚那張明顯糊的；拿不準的再請地端模型看，它也會看構圖（主體被切掉、歪斜、沒有主體）。
      剪影、夜景、追焦這類刻意的拍法，模型會說可以留。你挑選過、給過星等、放進展覽或聚會裡留下的照片不會列出來；每串連拍最清楚的那張不會被勾。</p>
    <div class="row wrap">
      <span class="grow">相片庫 ${n0(d.total)} 張，列出 <b>${n0(d.listed)}</b> 張可能該刪，已勾 <b>${n0(d.selected)}</b> 張（約 ${mbs(d.bytes)}）${d.to_check ? `，${d.to_check} 張可疑的還沒請模型看` : ''}。</span>
      <button class="btn" onClick=${() => startJob('/cleanup/scan')}>重新找</button>
      <button class="btn local" disabled=${!local.ok || !n} title=${local.ok ? '' : '地端模型沒有連上'} onClick=${() => startJob('/cleanup/check', { everything: all })}>${n ? `地端模型看${all ? '全部' : '可疑的'}（${n0(n)} 張，約 ${mins >= 90 ? `${(mins / 60).toFixed(1)} 小時` : `${mins} 分鐘`}）` : '沒有可疑的要給模型看'}</button>
      <button class="btn primary" disabled=${!d.selected} onClick=${trash}>移到垃圾桶（${n0(d.selected)} 張）</button>
    </div>
    <div class="legend small muted">理由：<b class="rb sure">糊</b>模糊 <b class="rb sure">串</b>連拍裡較糊 <b class="rb sure">暗</b>太暗 <b class="rb sure">曝</b>過曝
      <b class="rb sure">空</b>誤按 <b class="rb sure">構</b>構圖　　<b class="rb sure">紅底</b>確定 <b class="rb doubt">框線</b>可疑，可以請模型看　點縮圖切換「刪／留」，滑過看細節</div>
    <label class="check small"><input type="checkbox" checked=${all} onChange=${(e) => setAll(e.target.checked)} /> 也請模型逐張看構圖：還沒看過的 ${n0(d.unlooked)} 張都看，比較久</label>
    ${!d.listed && html`<div class="empty"><p>${d.scanned_at ? '沒有找到明顯有問題的照片。' : '按「重新找」開始。之後每次分析完也會自動找一次。'}</p></div>`}
    ${d.groups.map((g) => {
      const on = g.items.filter((it) => it.on).length;
      return html`<section class="part" key=${g.k}>
        <div class="row"><h2 class="grow">${g.label}　<span class="small muted">${g.items.length} 張，勾了 ${on} 張</span></h2>
          <a class="small" onClick=${() => sel(g.items.map((it) => it.photo_id), true)}>全勾</a>
          <a class="small" onClick=${() => sel(g.items.map((it) => it.photo_id), false)}>全不勾</a>
          <a class="small faint" onClick=${() => sel(g.items.map((it) => it.photo_id), null)}>照程式的</a></div>
        <p class="small muted">${g.desc}</p>
        <div class="ptiles">${g.items.map((it) => {
          const m = it.model;
          const bs = badges(it);
          const tip = [it.file, ...it.reasons.map((r) => `${r.level === 'sure' ? '確定' : '可疑'}・${WHY[r.k][1]}${r.detail ? `：${r.detail}` : ''}`),
            m && `地端模型：${m.delete ? '該刪' : m.intended ? '刻意的拍法，可以留' : '可以留'}${m.why ? `（${m.why}）` : ''}${m.problems.length ? `，${m.problems.join('、')}` : ''}`,
            it.protect && '這串連拍最清楚的一張，不會自動勾'].filter(Boolean).join('\n');
          return html`<div key=${it.photo_id} class="cwrap"><div class="ptile ctile ${it.on ? 'drop' : ''}">
            <img loading="lazy" src=${thumb(it.photo_id)} alt="" onClick=${() => sel([it.photo_id], !it.on)}
              onMouseMove=${(e) => peek.show(it, e)} onMouseLeave=${() => peek.hide()} />
            <span class="why">${bs.map((b) => html`<b key=${b.c} class=${b.cls} title=${b.t}>${b.c}</b>`)}</span>
            <span class="tick ${it.on ? 'on' : ''}" onClick=${() => sel([it.photo_id], !it.on)}>${it.on ? '刪' : '留'}</span>
            <span class="tags">${it.protect && html`<span class="chip local">這串最清楚</span>`}
              ${m && !m.delete && html`<span class="chip local">模型：${m.intended ? '刻意的' : '可以留'}</span>`}</span>
            <a class="zoom" onClick=${() => setView({ ids, index: ids.indexOf(it.photo_id) })} title="看大圖"><${Icon} name="search" size=${13} /></a>
            </div><div class="cap ${it.on ? 'on' : ''}" title=${tip}>
              ${best(it) && html`<a onClick=${() => setView({ ids: [best(it), it.photo_id], index: 1 })} title="和這串最清楚的那張切換比較（← →）">對照</a>`}<span>${caption(it)}</span></div></div>`;
        })}</div></section>`;
    })}
    ${view && html`<${PhotoViewer} ids=${view.ids} index=${view.index} onClose=${() => { setView(null); load(); }} />`}
    ${!view && html`<${Peek} at=${peek.at} />`}
  </div>`;
}
