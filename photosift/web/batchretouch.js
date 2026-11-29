// Batch retouching: the on-device model proposes an edit for many photos; the user looks at before and after
// and takes or turns down each one, or all of them. Nothing is applied by the proposing.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, thumb, n0 } from './ui.js';
import { PhotoViewer } from './library.js';

const after = (pid, recipe) => `/api/edit/${pid}/render?px=640&r=${encodeURIComponent(JSON.stringify(recipe || {}))}`;

export function BatchRetouch() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [d, setD] = useState(null);
  const [scope, setScope] = useState('picks');
  const [edges, setEdges] = useState(false);
  const [limit, setLimit] = useState(null);
  const [shown, setShown] = useState(24);
  const [open, setOpen] = useState(null); // a photo opened in the editor
  const load = useCallback(() => api(`/retouch-batch?scope=${scope}${edges ? '&edges=1' : ''}`).then(setD).catch(fail), [scope, edges]);
  useEffect(() => { load(); }, [jobTick, scope, edges]);
  if (!d) return html`<p class="muted"><span class="spin"></span> 正在看有哪些照片…</p>`;
  const local = status ? status.local : {};
  const p = d.plan;
  const n = limit ?? Math.min(50, Math.max(p.waiting, 1));
  const decide = async (ids, action, msg) => {
    try {
      const r = await api('/retouch-batch/decide', { body: { ids, action } });
      setD({ ...d, ...r });
      toast(msg(r) + (r.skipped ? `　${r.skipped} 張你後來自己改過，沒有動。` : ''));
      load();
    } catch (e) { fail(e); }
  };
  const pend = d.pending;

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>讓地端模型替相片庫決定後製</h2>
      <p class="muted">${'地端模型帶著後製研習學到的筆記，一張一張看照片、提出後製，不花 token。它只是提案：每一張都會列出前後對照，你按「採用」才會成為那張照片的後製。原始檔不會被更動，採用之後也可以取消。'}</p>
      <ul class="plain small muted">
        <li>${'已經有後製的照片（你自己修的，或之前採用的）不會再提案，所以不會蓋掉你的調整。'}</li>
        <li>${'它覺得不需要修的照片不會列出來。後製筆記更新之後，還沒採用的照片可以重新提案。'}</li>
        <li>${'採用後，圖庫、評比和報名都會改用後製版；已經評過分的比賽會標示需要重評。'}</li>
      </ul>
      <div class="row wrap">
        <label class="opt"><input type="radio" name="scope" checked=${scope === 'picks'} onChange=${() => { setScope('picks'); setLimit(null); }} />
          <span><b>我挑選的照片</b>　<span class="small muted">${n0(p.picks)} 張</span></span></label>
        <label class="opt"><input type="radio" name="scope" checked=${scope === 'all'} onChange=${() => { setScope('all'); setLimit(null); }} />
          <span><b>整個相片庫</b>　<span class="small muted">去除連拍重複和你淘汰的；挑選的先處理，其餘依分數由高到低</span></span></label>
      </div>
      <label class="opt"><input type="checkbox" checked=${edges} onChange=${(e) => { setEdges(e.target.checked); setLimit(null); }} />
        <span><b>也請它檢查邊角的路人和雜物</b>　<span class="small muted">邊上有多餘的東西時會提出裁切，邊緣乾淨的不裁。小模型給的裁切範圍不一定準，採用前請看一下對照。</span></span></label>
      <div class="row wrap">
        <div class="field" style="width:230px"><span>這次處理幾張（還有 ${n0(p.waiting)} 張等著）</span>
          <input type="number" min="1" value=${n} onInput=${(e) => setLimit(e.target.value)} /></div>
        <button class="btn local" disabled=${running || !local.ok || !p.waiting} title=${local.ok ? '' : local.error}
          onClick=${() => startJob('/retouch-batch/run', { limit: +n || 0, scope, edges, rounds: 1 })}><${Icon} name="chip" size=${14} /> 開始提案</button>
        <span class="small muted">${`這個範圍共 ${n0(p.photos)} 張：${n0(p.edited)} 張已經有後製、${n0(p.done)} 張提過案了。`}
          ${p.rules ? `後製筆記目前 ${p.rules} 條。` : html`後製筆記還是空的，它會照一般原則修；先辦幾場<a onClick=${() => go('mentor', 'retouch')}>後製研習</a>效果比較好。`}
          ${'每張要看兩次（提案、再檢查自己修的結果），中途可以取消，做完的會保留。'}</span>
      </div>
      ${!local.ok && html`<p class="note">地端模型沒有連上：${local.error}</p>`}
    </div>

    <div class="card stack">
      <div class="row wrap"><h2 class="grow">等你決定的提案　${pend.length ? `${pend.length} 張` : ''}</h2>
        ${pend.length > 0 && html`<button class="btn primary" onClick=${() => decide(pend.map((x) => x.id), 'accept', (r) => `採用了 ${r.done} 張。`)}>全部採用</button>
          <button class="btn ghost" onClick=${() => decide(pend.map((x) => x.id), 'reject', (r) => `${r.done} 張維持原樣。`)}>全部不要</button>`}</div>
      ${pend.length === 0 ? html`<p class="muted">${d.counts.none || d.counts.applied || d.counts.rejected
          ? `目前沒有等著決定的提案。${d.counts.none ? `有 ${d.counts.none} 張它看過之後認為不需要修。` : ''}` : '還沒有提案。按上面的「開始提案」。'}</p>`
        : html`<p class="small muted">每一格左邊是原圖，右邊是它提出的後製。點圖可以開修圖畫面自己微調。</p>
          <div class="pairs">${pend.slice(0, shown).map((x) => html`<${Pair} key=${x.id} x=${x} onOpen=${() => setOpen(x.id)}>
            <button class="btn sm primary" onClick=${() => decide([x.id], 'accept', () => '已採用。')}>採用</button>
            <button class="btn sm ghost" onClick=${() => decide([x.id], 'reject', () => '這張維持原樣。')}>不要</button><//>`)}</div>
          ${pend.length > shown && html`<button class="btn" onClick=${() => setShown(shown + 24)}>再看 ${Math.min(24, pend.length - shown)} 張（還有 ${pend.length - shown} 張）</button>`}`}
    </div>

    ${d.applied.length > 0 && html`<details class="card">
      <summary style="cursor:pointer"><b>已經採用的　${d.applied.length} 張</b>　<span class="small muted">想反悔可以在這裡取消</span></summary>
      <div class="stack" style="margin-top:12px">
        <div class="row"><span class="grow small muted">取消採用會清除那張照片的後製、回到原圖；你採用後又自己調整過的不會被清掉。</span>
          <button class="btn ghost sm" onClick=${() => decide(d.applied.map((x) => x.id), 'revert', (r) => `取消了 ${r.done} 張的後製。`)}>全部取消採用</button></div>
        <div class="pairs">${d.applied.slice(0, shown).map((x) => html`<${Pair} key=${x.id} x=${x} onOpen=${() => setOpen(x.id)}>
          ${x.unchanged_since ? html`<button class="btn sm ghost" onClick=${() => decide([x.id], 'revert', () => '已取消，回到原圖。')}>取消採用</button>`
            : html`<span class="chip">你之後又調整過</span>`}<//>`)}</div>
      </div>
    </details>`}
    ${open != null && html`<${PhotoViewer} ids=${[open]} index=${0} startMode="edit" onClose=${() => { setOpen(null); load(); }} onPatch=${() => {}} />`}
  </div>`;
}

function Pair({ x, onOpen, children }) {
  return html`<div class="pair">
    <div class="ba" onClick=${onOpen} title="開啟修圖畫面">
      <img loading="lazy" src=${thumb(x.id, true)} alt="原圖" />
      <img loading="lazy" src=${after(x.id, x.recipe)} alt="後製" /></div>
    <div class="stack gap-s">
      <span class="small">${x.words}${x.crop ? html` <span class="chip cloud">有裁切</span>` : ''}</span>
      ${x.summary ? html`<span class="small muted">${x.summary}</span>` : ''}
      <div class="row wrap gap-s">${children}</div>
    </div>
  </div>`;
}
