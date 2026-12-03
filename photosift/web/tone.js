// The colour master: tone templates from the user's own photos (and a few built in), applied to one photo in the
// editor or proposed for many, and a check of whether a series holds together.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, thumb, n0, Dialog } from './ui.js';

const BANDS = [['red', '紅', 0], ['orange', '橙', 30], ['yellow', '黃', 60], ['green', '綠', 120], ['aqua', '青', 180], ['blue', '藍', 225], ['purple', '紫', 270], ['magenta', '洋紅', 320]];
const after = (pid, recipe, px = 640) => `/api/edit/${pid}/render?px=${px}&r=${encodeURIComponent(JSON.stringify(recipe || {}))}`;
const LEARNED_CHIP = { edits: 'good', library: '', few: 'bad', look: 'bad', builtin: 'local' };

export function ToneCard({ t }) {
  const c = t.card;
  return html`<div class="tonecard" title="暗部、中間調、亮部的色偏；下方是黑位到白位的範圍，和各色相的飽和度">
    <div class="tints">${['sh', 'mid', 'hi'].map((k) => html`<i style=${`background:${c.tints[k] || 'var(--panel-3)'}`} title=${{ sh: '暗部', mid: '中間調', hi: '亮部' }[k]}></i>`)}</div>
    <div class="range"><i style=${`left:${c.tone[0] * 100}%;right:${100 - c.tone[2] * 100}%`}></i><b style=${`left:${c.tone[1] * 100}%`}></b></div>
    <div class="bands">${c.bw ? html`<span class="small muted">黑白</span>` : BANDS.map(([k, , h]) => html`<i title=${k} style=${`background:hsl(${h} 70% 55%);opacity:${c.bands[k] ? 0.25 + Math.min(c.bands[k] * 1.5, 0.75) : 0.08}`}></i>`)}</div>
  </div>`;
}

export function ToneMaster() {
  const { jobTick, running, startJob } = useApp();
  const [d, setD] = useState(null);
  const [making, setMaking] = useState(false);
  const [b, setB] = useState({ key: '', scope: 'picks', exhibition_id: null, strength: 0.8, mode: 'style', correct: true });
  const [shown, setShown] = useState(24);
  const [xid, setXid] = useState(null);
  const [cons, setCons] = useState(null);
  const load = useCallback(() => api('/tone').then((r) => { setD(r); setB((cur) => (cur.key ? cur : { ...cur, key: r.templates[0] && r.templates[0].key })); }).catch(fail), []);
  useEffect(() => { load(); }, [jobTick]);
  useEffect(() => { if (xid) { setCons(null); api('/tone/consistency/' + xid).then(setCons).catch(fail); } }, [xid, jobTick]);
  if (!d) return html`<div class="page"><p class="muted"><span class="spin"></span> 讀取中…</p></div>`;
  const mine = d.templates.filter((t) => t.kind === 'user');
  const built = d.templates.filter((t) => t.kind === 'builtin');
  const cur = d.templates.find((t) => t.key === b.key);
  const decide = async (ids, action, msg) => {
    try { const r = await api('/tone/decide', { body: { ids, action } }); setD({ ...d, ...r }); toast(msg(r) + (r.skipped ? `　${r.skipped} 張之後被改過，沒有動。` : '')); } catch (e) { fail(e); }
  };
  const rename = async (t) => {
    const name = window.prompt('範本名稱', t.name);
    if (name && name.trim()) { try { await api('/tone/templates/' + t.key.slice(1), { method: 'PATCH', body: { name } }); load(); } catch (e) { fail(e); } }
  };
  const remove = async (t) => {
    if (!window.confirm(`刪除範本「${t.name}」？已經套用到照片上的色調不受影響。`)) return;
    try { await api('/tone/templates/' + t.key.slice(1), { method: 'DELETE' }); load(); } catch (e) { fail(e); }
  };
  const card = (t) => html`<div class="tpl ${b.key === t.key ? 'on' : ''}" key=${t.key} onClick=${() => setB({ ...b, key: t.key, mode: t.can_copy ? b.mode : 'style' })}>
    ${t.photo_ids.length ? html`<div class="refs">${t.photo_ids.slice(0, 4).map((id) => html`<img loading="lazy" src=${thumb(id)} alt="" />`)}</div>` : ''}
    <div class="row gap-s"><b class="grow">${t.name}</b><span class="chip ${LEARNED_CHIP[t.learned]}" title="這個範本的色調是怎麼來的">${t.kind === 'builtin' ? '內建' : t.learned_zh}</span></div>
    <${ToneCard} t=${t} />
    ${t.note && html`<span class="small muted">${t.note}</span>`}
    ${t.kind === 'user' && html`<div class="row gap-s"><a class="small" onClick=${(e) => { e.stopPropagation(); rename(t); }}>改名</a>
      <a class="small" onClick=${(e) => { e.stopPropagation(); remove(t); }}>刪除</a></div>`}
  </div>`;

  return html`<div class="page">
    <div class="page-head"><h1>調色大師</h1>
      <span class="sub">把你得意的照片存成色調範本，套到其他照片上。每張照片會先依自己的光線校正，再套上範本的色調；原始檔不會被更動。</span>
      <span class="grow"></span><button class="btn primary" onClick=${() => setMaking(true)}><${Icon} name="check" size=${14} /> 建立範本</button></div>
    <div class="stack" style="gap:18px">
      <div class="card stack">
        <h2>我的範本${mine.length ? `　${mine.length} 個` : ''}</h2>
        ${mine.length === 0 ? html`<p class="muted">${'還沒有自己的範本。按右上角「建立範本」，選 1 到 8 張色調一致、你最滿意的照片。'}</p>` : html`<div class="tpls">${mine.map(card)}</div>`}
        <p class="small muted">${'範本學的是「色調是怎麼做出來的」，不是照片的內容：黑位白位、暗部亮部的色偏、各個顏色往哪裡推。'}
          <b>在 PhotoSift 修過的照片最準</b>${'，因為知道修圖前後差在哪裡（實測能把其他照片帶到範本色調的四成到九成以上）。沒修過或在別處修的照片，會和你平常的照片比較，需要至少 3 張；只有 1、2 張時只套一半，標示為可能不準。'}</p>
      </div>
      <div class="card stack"><h2>內建範本</h2><p class="small muted">起手用的。想改成自己的版本：先套到一張照片、用滑桿微調，再用那張照片建立範本。</p>
        <div class="tpls">${built.map(card)}</div></div>

      <div class="card stack">
        <h2>套用到很多張照片</h2>
        <p class="small muted">${'每張照片先列出前後對照，你採用才會生效。已經有後製的照片，範本會疊在你的調整上（保留裁切、轉正、曝光和白平衡，只換掉色調）。單張照片可以在修圖畫面的「調色大師」套用。'}</p>
        <div class="row wrap">
          <div class="field" style="width:220px"><span>範本</span><select value=${b.key} onChange=${(e) => { const t = d.templates.find((x) => x.key === e.target.value); setB({ ...b, key: e.target.value, mode: t && t.can_copy ? b.mode : 'style' }); }}>
            ${d.templates.map((t) => html`<option value=${t.key}>${t.kind === 'builtin' ? '內建：' : ''}${t.name}</option>`)}</select></div>
          <div class="field" style="width:220px"><span>範圍</span><select value=${b.scope === 'exhibition' ? `x${b.exhibition_id}` : b.scope}
            onChange=${(e) => { const v = e.target.value; setB(v.startsWith('x') ? { ...b, scope: 'exhibition', exhibition_id: +v.slice(1) } : { ...b, scope: v, exhibition_id: null }); }}>
            <option value="picks">我挑選的照片</option><option value="all">整個相片庫</option>
            ${d.exhibitions.map((x) => html`<option value=${`x${x.id}`}>展覽：${x.name}</option>`)}</select></div>
          <div class="field" style="width:200px"><span>強度 ${Math.round(b.strength * 100)}%</span>
            <input type="range" min="0.2" max="1" step="0.05" value=${b.strength} onInput=${(e) => setB({ ...b, strength: +e.target.value })} /></div>
        </div>
        <div class="row wrap">
          ${cur && cur.can_copy && html`<div class="seg"><button class=${b.mode === 'style' ? 'on' : ''} onClick=${() => setB({ ...b, mode: 'style' })}>學色調（建議）</button>
            <button class=${b.mode === 'copy' ? 'on' : ''} onClick=${() => setB({ ...b, mode: 'copy' })}>直接複製調整</button></div>`}
          <label class="check"><input type="checkbox" checked=${b.correct} onChange=${(e) => setB({ ...b, correct: e.target.checked })} />先校正每張照片的曝光和偏色（夕陽、夜景的暖色會保留）</label>
          <span class="grow"></span>
          <button class="btn primary" disabled=${running || !b.key} onClick=${() => startJob('/tone/batch', b)}>列出提案</button>
        </div>
      </div>

      ${(d.pending.length > 0 || d.applied.length > 0) && html`<div class="card stack">
        <div class="row wrap"><h2 class="grow">等你決定的提案${d.pending.length ? `　${d.pending.length} 張` : ''}</h2>
          ${d.pending.length > 0 && html`<button class="btn primary" onClick=${() => decide(d.pending.map((x) => x.id), 'accept', (r) => `採用了 ${r.done} 張。`)}>全部採用</button>
            <button class="btn ghost" onClick=${() => decide(d.pending.map((x) => x.id), 'reject', (r) => `${r.done} 張維持原樣。`)}>全部不要</button>`}</div>
        ${d.pending.length === 0 ? html`<p class="muted">沒有等著決定的提案。</p>` : html`<div class="pairs">${d.pending.slice(0, shown).map((x) => html`<div class="pair" key=${x.id}>
          <div class="ba"><img loading="lazy" src=${after(x.id, null).replace('r=%7B%7D', 'r=saved')} alt="現在" /><img loading="lazy" src=${after(x.id, x.recipe)} alt="套用後" /></div>
          <div class="stack gap-s"><span class="small"><b>${x.name}</b>　${x.words}</span>
            <div class="row gap-s"><button class="btn sm primary" onClick=${() => decide([x.id], 'accept', () => '已採用。')}>採用</button>
              <button class="btn sm ghost" onClick=${() => decide([x.id], 'reject', () => '這張維持原樣。')}>不要</button></div></div></div>`)}</div>
          ${d.pending.length > shown && html`<button class="btn" onClick=${() => setShown(shown + 24)}>再看 ${Math.min(24, d.pending.length - shown)} 張</button>`}`}
        ${d.applied.length > 0 && html`<details><summary class="small muted" style="cursor:pointer">已經採用的 ${d.applied.length} 張（可以取消）</summary>
          <div class="row wrap gap-s" style="margin-top:8px"><button class="btn sm ghost" onClick=${() => decide(d.applied.map((x) => x.id), 'revert', (r) => `取消了 ${r.done} 張，回到套用前的樣子。`)}>全部取消採用</button>
            <span class="small muted">取消會回到套用前的調整；之後又自己改過的不會動。</span></div></details>`}
      </div>`}

      <div class="card stack">
        <h2>系列色調一致度</h2>
        <p class="small muted">挑一個展覽，看哪幾張作品的色調和整個系列不一樣：偏亮偏暗、黑位、飽和度、偏暖偏冷。差很多的，可以用上面的「套用到很多張照片」把整個系列套同一個範本。</p>
        <div class="field" style="width:280px"><span>展覽</span><select value=${xid || ''} onChange=${(e) => setXid(+e.target.value || null)}>
          <option value="">選一個展覽…</option>${d.exhibitions.map((x) => html`<option value=${x.id}>${x.name}</option>`)}</select></div>
        ${xid && !cons && html`<p class="muted"><span class="spin"></span> 量測中…</p>`}
        ${cons && (cons.works.length === 0 ? html`<p class="muted">這個展覽的作品不到 3 張，比不出來。</p>`
          : html`<p class="small">${cons.strays ? `${cons.strays} 張和系列明顯不一致（紅框）。其他標籤是小的差異，不一定要處理：雪地本來就比寺院亮。` : '整個系列的色調大致一致。標籤是小的差異，不一定要處理。'}</p>
            <div class="cons">${cons.works.map((w) => html`<div key=${w.photo_id} class=${w.stray ? 'stray' : ''}>
              <img loading="lazy" src=${thumb(w.photo_id)} alt="" />
              <div class="row wrap gap-s">${w.notes.length ? w.notes.map((n) => html`<span class="chip bad">${n}</span>`) : html`<span class="chip good">一致</span>`}</div></div>`)}</div>`)}
      </div>
    </div>
    ${making && html`<${MakeTemplate} onClose=${() => setMaking(false)} onMade=${() => { setMaking(false); load(); }} />`}
  </div>`;
}

function MakeTemplate({ onClose, onMade }) {
  const [source, setSource] = useState('pick');
  const [list, setList] = useState(null);
  const [sel, setSel] = useState([]);
  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setList(null);
    api(`/photos?limit=240&${source === 'pick' ? 'flag=pick&sort=score' : source === 'edited' ? 'edited=1&sort=score' : 'sort=score'}`).then((r) => setList(r.items)).catch(fail);
  }, [source]);
  const toggle = (id) => setSel((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : cur.length < 8 ? [...cur, id] : cur));
  const make = async () => {
    setBusy(true);
    try { const t = await api('/tone/templates', { body: { name, photo_ids: sel, note } }); toast(`建立了範本「${t.name}」：${t.learned_zh}。`); onMade(); } catch (e) { fail(e); }
    setBusy(false);
  };
  return html`<${Dialog} wide title="建立色調範本" sub="選 1 到 8 張色調一致、你最滿意的照片。修過的照片會用修過的樣子。" onClose=${onClose}
    footer=${html`<span class="small muted grow">已選 ${sel.length} 張${sel.length > 0 && sel.length < 3 ? '。沒在 PhotoSift 修過的照片少於 3 張時，只會套一半的色調' : ''}</span>
      <button class="btn" onClick=${onClose}>取消</button>
      <button class="btn primary" disabled=${!sel.length || busy} onClick=${make}>${busy ? html`<span class="spin"></span> 量測中…` : '建立'}</button>`}>
    <div class="row wrap" style="margin-bottom:10px">
      <div class="field" style="width:200px"><span>名稱</span><input type="text" maxlength="30" value=${name} placeholder="例如：京都暖霧" onInput=${(e) => setName(e.target.value)} /></div>
      <div class="field grow"><span>說明（選填）：適合什麼照片</span><input type="text" maxlength="200" value=${note} placeholder="例如：陰天的街景與寺院" onInput=${(e) => setNote(e.target.value)} /></div>
    </div>
    <div class="seg" style="margin-bottom:10px"><button class=${source === 'pick' ? 'on' : ''} onClick=${() => setSource('pick')}>我挑選的</button>
      <button class=${source === 'edited' ? 'on' : ''} onClick=${() => setSource('edited')}>修過的</button>
      <button class=${source === 'all' ? 'on' : ''} onClick=${() => setSource('all')}>整個相片庫</button></div>
    ${!list ? html`<div class="row muted"><span class="spin"></span> 讀取中…</div>` : list.length === 0 ? html`<p class="muted">這裡沒有照片。</p>`
      : html`<div class="pickgrid">${list.map((p) => html`<div key=${p.id} class=${sel.includes(p.id) ? 'on' : ''} onClick=${() => toggle(p.id)}>
          <img loading="lazy" src=${thumb(p.id, false, p.edited ? 1 : 0)} alt="" />${sel.includes(p.id) && html`<b>${sel.indexOf(p.id) + 1}</b>`}
          ${p.edited ? html`<span class="chip fresh">修過</span>` : ''}</div>`)}</div>`}
  <//>`;
}

// In the editor: apply a template to this photo, or ask which suits it.
export function ToneBox({ photo, recipe, setRecipe }) {
  const { status } = useApp();
  const [list, setList] = useState(null);
  const [key, setKey] = useState('');
  const [strength, setStrength] = useState(0.8);
  const [mode, setMode] = useState('style');
  const [correct, setCorrect] = useState(true);
  const [prev, setPrev] = useState(null);
  const [busy, setBusy] = useState('');
  const [rec, setRec] = useState(null);
  const [judged, setJudged] = useState(null);
  useEffect(() => { api('/tone').then((r) => { setList(r.templates); setKey((k) => k || (r.templates[0] && r.templates[0].key)); }).catch(fail); }, []);
  useEffect(() => { setRec(null); setJudged(null); setPrev(null); }, [photo.id]);
  if (!list) return null;
  const t = list.find((x) => x.key === key);
  const cloud = status ? status.cloud : {};
  const apply = async (k, s = strength) => {
    setBusy('apply');
    try {
      const p = await api('/tone/apply', { body: { photo_id: photo.id, key: k, strength: s, mode, correct, current: recipe } });
      setPrev(recipe); setRecipe(p.recipe); setKey(k);
      api('/tone/used', { body: { photo_id: photo.id, key: k } }).catch(() => {});
      toast(`已套用「${p.name}」${p.how === 'style' ? '（學色調）' : p.how === 'copy' ? '（複製調整）' : ''}${Object.keys(p.correction || {}).length ? '，並先校正了這張照片的光線' : ''}。可以再用下面的滑桿微調。`);
    } catch (e) { fail(e); }
    setBusy('');
  };
  const recommend = async () => {
    setBusy('rec'); setJudged(null);
    try { setRec(await api('/tone/recommend', { body: { photo_id: photo.id, strength, use_model: !!(status && status.local.ok) } })); } catch (e) { fail(e); }
    setBusy('');
  };
  const judge = async () => {
    if (!window.confirm(`把這張照片現在的樣子和 ${rec.candidates.length} 個色調版本（共 ${rec.candidates.length + 1} 張縮圖）送給 ${cloud.label} 盲評？大約 3,000～6,000 tokens。`)) return;
    setBusy('judge');
    try { setJudged(await api('/tone/judge', { body: { photo_id: photo.id, keys: rec.candidates.map((c) => c.key), strength } })); } catch (e) { fail(e); }
    setBusy('');
  };
  const score = (k) => judged && judged.scores[k] && judged.scores[k].overall;
  return html`<div class="sugg tonebox">
    <div class="row"><span class="chip cloud">調色大師</span><span class="grow"></span>
      ${prev && html`<a class="small" onClick=${() => { setRecipe(prev); setPrev(null); }}>復原套用前</a>`}</div>
    <div class="row gap-s">
      <select class="grow" value=${key} onChange=${(e) => { setKey(e.target.value); const x = list.find((y) => y.key === e.target.value); if (!(x && x.can_copy)) setMode('style'); }}>
        ${list.map((x) => html`<option value=${x.key}>${x.kind === 'builtin' ? '內建：' : ''}${x.name}</option>`)}</select>
      <button class="btn sm primary" disabled=${!!busy} onClick=${() => apply(key)}>${busy === 'apply' ? html`<span class="spin"></span>` : ''} 套用</button></div>
    ${t && html`<${ToneCard} t=${t} />`}
    <div class="slider"><span class="n">強度</span><input type="range" min="0.2" max="1" step="0.05" value=${strength} onInput=${(e) => setStrength(+e.target.value)} />
      <b class="num">${Math.round(strength * 100)}%</b></div>
    <div class="row wrap gap-s small">
      ${t && t.can_copy && html`<label class="check small"><input type="checkbox" checked=${mode === 'copy'} onChange=${(e) => setMode(e.target.checked ? 'copy' : 'style')} />直接複製範本的調整</label>`}
      <label class="check small"><input type="checkbox" checked=${correct} onChange=${(e) => setCorrect(e.target.checked)} />先校正這張的光線</label></div>
    <div class="row wrap gap-s"><button class="btn sm local" disabled=${!!busy} onClick=${recommend}>${busy === 'rec' ? html`<span class="spin"></span>` : html`<${Icon} name="chip" size=${13} />`} 推薦適合的色調</button>
      ${rec && html`<button class="btn sm" disabled=${!!busy || !cloud.has_key} onClick=${judge}>${busy === 'judge' ? html`<span class="spin"></span>` : html`<${Icon} name="cloud" size=${13} />`} 請 ${cloud.label || '外部模型'} 盲評</button>`}</div>
    ${rec && html`<div class="recs">${rec.candidates.map((c) => html`<div class="rec ${rec.pick && rec.pick.key === c.key ? 'picked' : ''} ${judged && judged.best === c.key ? 'best' : ''}" key=${c.key} onClick=${() => apply(c.key)} title="點一下套用">
        <img loading="lazy" src=${after(photo.id, c.recipe, 320)} alt="" />
        <span class="small"><b>${c.name}</b>${score(c.key) ? `　${score(c.key)} 分` : ''}</span></div>`)}</div>
      ${rec.pick && html`<p class="small muted">${rec.pick.key ? `地端模型建議「${(rec.candidates.find((c) => c.key === rec.pick.key) || {}).name}」` : '地端模型認為都不適合，維持現在的樣子'}：${rec.pick.reason}</p>`}
      ${judged && html`<p class="small muted">${`${cloud.label} 盲評：現在的樣子 ${score('now') || '—'} 分；最高分是${judged.best === 'now' ? '不套用' : `「${(rec.candidates.find((c) => c.key === judged.best) || {}).name}」`}。用了 ${n0(judged.tokens)} tokens。`}</p>`}`}
  </div>`;
}
